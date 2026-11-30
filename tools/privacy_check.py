#!/usr/bin/env python3
"""Block commits and pushes that would publish private information.

The repository is meant to be public. Deployment-specific settings live in
files Git ignores (.env, compose.local.yaml, data/, secrets/). This check is
the safety net in case something private ends up in a commit anyway.

Modes:
  --staged          scan staged changes (pre-commit hook)
  --pre-push        scan every commit about to be pushed (pre-push hook; reads
                    the ref list from stdin)
  --tree [REV]      scan all tracked files at REV, default HEAD (CI)
  --history         scan author/committer e-mails and messages of all commits (CI)

What it looks for:
  * files that must never be committed (.env, compose.local.yaml, data/, ...)
  * private keys, Tailscale host names and addresses, private IPv4 addresses
  * e-mail addresses other than GitHub no-reply and example domains
  * author/committer e-mails other than GitHub no-reply addresses
  * your own private strings: every line of .privacy-denylist (ignored by Git),
    the deployment values in .env, and the Jellyfin API key itself (read from
    the key file named in .env; the key is never printed)

A line containing "privacy-check: allow" is skipped. Findings are printed with
the matched text masked. Exit status 1 means "do not publish".
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                           check=True).stdout.strip())

FORBIDDEN_PATHS = [
    re.compile(p) for p in (
        r"(^|/)\.env$", r"(^|/)\.env\.(?!example$)[^/]+$", r"(^|/)compose\.local\.ya?ml$",
        r"(^|/)compose\.override\.ya?ml$", r"^data/", r"^secrets/", r"\.sqlite3?$", r"\.db$",
        r"(^|/)\.privacy-denylist$", r"(^|/)creds[^/]*\.json$", r"\.(pem|key|p12|pfx)$",
        r"(^|/)id_(rsa|ed25519|ecdsa)[^/]*$", r"(^|/)bodies[^/]*\.bin$",
    )
]

ALLOWED_EMAIL_DOMAINS = ("users.noreply.github.com", "example.com", "example.org", "example.net",
                         "example.test", "test", "invalid", "localhost")
ALLOWED_EMAILS = {"noreply@github.com", "git@github.com"}

# Documented example values that look private but are not.
ALLOWED_VALUES = re.compile(
    r"^(127\.0\.0\.1|0\.0\.0\.0|169\.254\.169\.254|172\.16\.0\.0|172\.31\.250\.\d{1,3}"
    r"|10\.0\.0\.0|192\.168\.0\.0)$")

# Host-name labels too common to treat as private.
GENERIC_LABELS = {"localhost", "jellyfin", "media", "metadata", "editor", "server", "docker",
                  "internal", "local", "home", "example", "tailscale"}

BEGIN = "-----BEGIN"
RULES = [
    ("private key", re.compile(BEGIN + r" (?:[A-Z]+ )?PRIVATE KEY-----")),
    ("Tailscale host name", re.compile(r"\b[a-z0-9-]+\.[a-z0-9-]+\.ts\.net\b", re.I)),
    ("Tailscale address", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("Tailscale IPv6 address", re.compile(r"\bfd7a:115c:a1e0:[0-9a-f:]+", re.I)),
    ("private IPv4 address", re.compile(
        r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")),
    ("e-mail address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\b")),
    ("credential assignment", re.compile(
        r"(?i)\b(?:api[_-]?key|token|secret|passw(?:or)?d)\b\s*[:=]\s*[\"']?[A-Za-z0-9+/_\-]{24,}")),
]
ALLOW_MARKER = "privacy-check: allow"


def git(*args, binary=False):
    out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True)
    return out.stdout if binary else out.stdout.decode("utf-8", "replace")


def mask(text):
    text = text.strip()
    return text if len(text) <= 4 else text[:2] + "…" + text[-2:]


def email_allowed(addr):
    addr = addr.lower()
    return addr in ALLOWED_EMAILS or any(addr.endswith("@" + d) or addr.endswith("." + d)
                                         for d in ALLOWED_EMAIL_DOMAINS)


def local_secrets():
    """Private literals known only on this machine (never committed)."""
    values = []
    deny = ROOT / ".privacy-denylist"
    if deny.exists():
        for line in deny.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                values.append(("private string from .privacy-denylist", line))
    env = ROOT / ".env"
    key_file = None
    # Values documented in .env.example (also commented-out ones) are public.
    documented = set()
    example = ROOT / ".env.example"
    if example.exists():
        for line in example.read_text(encoding="utf-8").splitlines():
            _k, sep, value = line.lstrip("#").partition("=")
            if sep:
                documented.add(value.strip().strip("\"'"))
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            key, value = key.strip(), value.strip().strip("\"'")
            if not sep or key.startswith("#") or not value:
                continue
            if key == "JME_API_KEY_FILE_HOST":
                key_file = (ROOT / value) if value.startswith("./") else Path(value)
            if value in documented:
                continue
            if key in ("JME_PUBLIC_ORIGIN", "JME_JELLYFIN_PUBLIC_URL", "JME_JELLYFIN_URL"):
                host = re.sub(r"^[a-z]+://", "", value).split("/")[0].split(":")[0]
                if host and "example" not in host and host not in ("host.docker.internal", "jellyfin"):
                    values.append(("deployment host from .env", host))
                    # Single labels such as the machine or tailnet name, unless generic.
                    for label in host.split(".")[:-1]:
                        if len(label) >= 5 and not label.isdigit() and label.lower() not in GENERIC_LABELS:
                            values.append(("deployment host name from .env", label))
            elif key in ("JME_API_KEY_FILE_HOST", "JME_SOCKET_DIR", "JME_JELLYFIN_NETWORK", "JME_SUBNET",
                         "JME_GATEWAY") and not value.startswith("./") and "example" not in value:
                values.append(("deployment value from .env", value))
    if key_file is not None:
        try:
            key = key_file.read_text(encoding="ascii").strip()
            if len(key) >= 16:
                values.append(("Jellyfin API key", key))
        except OSError:
            pass  # not readable for this user: the other rules still apply
    return values


class Checker:
    def __init__(self, use_local=True):
        self.findings = []
        self.local = local_secrets() if use_local else []

    def add(self, where, rule, text=""):
        self.findings.append(f"{where}: {rule}" + (f" ({mask(text)})" if text else ""))

    def check_path(self, where, path):
        for pattern in FORBIDDEN_PATHS:
            if pattern.search(path):
                self.add(where, "file must never be committed")
                return

    def check_text(self, where, text):
        for i, line in enumerate(text.splitlines(), 1):
            if ALLOW_MARKER in line:
                continue
            for name, rx in RULES:
                for m in rx.finditer(line):
                    value = m.group(0)
                    if name == "e-mail address" and email_allowed(value):
                        continue
                    if name == "private IPv4 address" and ALLOWED_VALUES.match(value):
                        continue
                    self.add(f"{where}:{i}", name, value)
            low = line.lower()
            for name, value in dict.fromkeys(self.local):
                v = value.lower()
                # Plain words match as whole words (a name "Ann" must not flag
                # "Annual"); anything else (hosts, paths, keys) as a substring.
                hit = (re.search(r"(?<![\w])" + re.escape(v) + r"(?![\w])", low) if re.fullmatch(r"\w+", v)
                       else v in low)
                if hit:
                    self.add(f"{where}:{i}", name, "" if "key" in name else value)

    def check_blob(self, where, path, data):
        self.check_path(where, path)
        if b"\0" in data[:8192] or len(data) > 5_000_000:
            return
        self.check_text(where, data.decode("utf-8", "replace"))

    def check_commit(self, sha):
        meta = git("show", "-s", "--format=%ae%x00%ce%x00%B", sha)
        author, committer, message = meta.split("\0", 2)
        short = sha[:9]
        for role, addr in (("author", author), ("committer", committer)):
            if not email_allowed(addr.strip()):
                self.add(f"commit {short}", f"{role} e-mail is not a GitHub no-reply address", addr)
        self.check_text(f"commit {short} message", message)
        files = git("diff-tree", "-r", "--root", "--no-commit-id", "--name-only",
                    "--diff-filter=ACMRT", sha).splitlines()
        for path in files:
            self.check_blob(f"commit {short} {path}", path, git("show", f"{sha}:{path}", binary=True))


def commits_for_push(stdin_text):
    zero = "0" * 40
    commits = []
    for line in stdin_text.splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        _local_ref, local_sha, _remote_ref, remote_sha = parts
        if local_sha == zero:
            continue  # deleting a ref publishes nothing
        if remote_sha == zero:
            rng = [local_sha, "--not", "--remotes"]
        else:
            rng = [f"{remote_sha}..{local_sha}"]
        commits += git("rev-list", "--reverse", *rng).split()
    return list(dict.fromkeys(commits))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--pre-push", action="store_true")
    mode.add_argument("--tree", nargs="?", const="HEAD", metavar="REV")
    mode.add_argument("--history", action="store_true")
    ap.add_argument("remote", nargs="*", help=argparse.SUPPRESS)  # git passes remote name and URL
    a = ap.parse_args()
    c = Checker()
    if a.staged:
        for path in git("diff", "--cached", "--name-only", "--diff-filter=ACMRT").splitlines():
            c.check_blob(f"staged {path}", path, git("show", f":{path}", binary=True))
        what = "staged changes"
    elif a.pre_push:
        commits = commits_for_push(sys.stdin.read())
        for sha in commits:
            c.check_commit(sha)
        what = f"{len(commits)} commit(s) to push"
    elif a.history:
        commits = git("rev-list", "--all").split()
        for sha in commits:
            meta = git("show", "-s", "--format=%ae%x00%ce%x00%B", sha)
            author, committer, message = meta.split("\0", 2)
            for role, addr in (("author", author), ("committer", committer)):
                if not email_allowed(addr.strip()):
                    c.add(f"commit {sha[:9]}", f"{role} e-mail is not a GitHub no-reply address", addr)
            c.check_text(f"commit {sha[:9]} message", message)
        what = f"{len(commits)} commit(s)"
    else:
        files = git("ls-tree", "-r", "--name-only", a.tree).splitlines()
        for path in files:
            c.check_blob(path, path, git("show", f"{a.tree}:{path}", binary=True))
        what = f"{len(files)} file(s) at {a.tree}"
    if c.findings:
        print("privacy check FAILED for " + what + ":", file=sys.stderr)
        for f in c.findings:
            print("  " + f, file=sys.stderr)
        print("\nRemove the private data (or move it to .env / compose.local.yaml), then try again.\n"
              "Wrong e-mail? git config user.email <id>+<user>@users.noreply.github.com and\n"
              "git commit --amend --reset-author (or rebase) before pushing.\n"
              f"A false positive can be marked with '{ALLOW_MARKER}' on that line.", file=sys.stderr)
        return 1
    print(f"privacy check passed ({what})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
