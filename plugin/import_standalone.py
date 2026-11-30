#!/usr/bin/env python3
"""Inspect or stage a stopped standalone installation for the Jellyfin plugin."""
import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid

PLUGIN = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN.parent / "app"))
from jme.store import AUDIT_COLUMNS, Store  # noqa: E402

TABLES = ("meta", "grants", "audit", "change_requests")
BLOB_NAME = re.compile(r"([0-9a-f]{64})\.(jpg|png|webp)\Z")


def ident(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value) or not uuid.UUID(value).int:
        raise ValueError("A row contains an invalid ID.")
    return value


def inventory(path):
    data = json.loads(path.read_text())
    return ({ident(user["id"]) for user in data["users"] if not user["disabled"]},
            {ident(library["id"]) for library in data["libraries"]})


def parse(value, shape):
    result = json.loads(value)
    if not isinstance(result, shape):
        raise ValueError("A row contains an unexpected JSON shape.")
    return result


def verified_import(source, target, exported, apply=False):
    source = source.resolve()
    database = source / "editor.sqlite3"
    photos = source / "artwork-history"
    if not database.is_file() or database.is_symlink() or not photos.is_dir() or photos.is_symlink():
        raise ValueError("Source must contain a regular editor.sqlite3 and artwork-history directory.")
    if any(database.with_name(database.name + suffix).exists() for suffix in ("-wal", "-journal", "-shm")):
        raise ValueError("Source has SQLite sidecars. Stop the standalone writer and copy a consistent snapshot.")
    target = target.absolute()
    if source == target.resolve() or target.exists() or target.is_symlink():
        raise ValueError("Destination must be a new state directory.")
    if not target.parent.is_dir():
        raise ValueError("Destination parent directory must exist.")

    users, libraries = inventory(exported)
    mode = os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".metadata-editor-import-") as temp:
            stage = Path(temp) / "metadata-editor"
            stage.mkdir(mode=0o700)
            (stage / "artwork-history").mkdir(mode=0o700)
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as original, sqlite3.connect(stage / database.name) as copy:
                original.row_factory = sqlite3.Row
                original.execute("PRAGMA trusted_schema=OFF")
                original.execute("BEGIN")
                copy.executescript((PLUGIN / "schema.sql").read_text())
                tables = original.execute("SELECT name,type FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'").fetchall()
                if {row["name"] for row in tables if row["type"] == "table"} != set(TABLES) or any(
                        row["type"] not in {"table", "index"} for row in tables):
                    raise ValueError("Unexpected standalone schema objects.")
                if original.execute("PRAGMA user_version").fetchone()[0] != 0 or original.execute(
                        "PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("Unsupported or damaged standalone database.")

                for table in TABLES:
                    columns = [row[1] for row in copy.execute(f"PRAGMA table_info({table})")]
                    if columns != [row[1] for row in original.execute(f"PRAGMA table_info({table})")]:
                        raise ValueError("Unsupported standalone columns.")
                    fields = ",".join(columns)
                    values = ",".join("?" for _ in columns)
                    copy.executemany(f"INSERT INTO {table}({fields}) VALUES({values})",
                                     original.execute(f"SELECT {fields} FROM {table}"))
                copy.execute("DELETE FROM sqlite_sequence")
                copy.executemany("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",
                                 original.execute("SELECT name,seq FROM sqlite_sequence WHERE name IN ('audit','change_requests')"))

                anchor = original.execute("SELECT value FROM meta WHERE key='chain_anchor'").fetchone()
                previous = anchor[0] if anchor else "0" * 64
                if not re.fullmatch(r"[0-9a-f]{64}", previous):
                    raise ValueError("Invalid audit chain anchor.")
                count = 0
                referenced = set()
                required = set()
                for row in original.execute("SELECT * FROM audit ORDER BY id"):
                    record = {key: row[key] for key in AUDIT_COLUMNS}
                    previous = Store._chain(previous, record)
                    if previous != row["chain"]:
                        raise ValueError(f"Audit verification failed at row {row['id']}.")
                    datetime.fromisoformat(row["ts"])
                    for key in ("user_id", "item_id"):
                        if row[key] is not None:
                            ident(row[key])
                    for key, shape in (("fields", list), ("before", dict), ("after", dict), ("detail", dict)):
                        if row[key] is not None:
                            parse(row[key], shape)
                    if row["artwork_blob"]:
                        referenced.add(row["artwork_blob"])
                    count += 1
                withheld = []
                unavailable = []
                for row in original.execute("SELECT * FROM grants ORDER BY user_id"):
                    id_ = ident(row["user_id"])
                    scoped = {ident(library) for library in parse(row["library_ids"], list)}
                    bound = parse(row["tailscale_logins"], list)
                    if any(not isinstance(login, str) for login in bound):
                        raise ValueError("Invalid tailnet login list.")
                    withheld.append(id_)
                    if id_ not in users or not scoped <= libraries:
                        unavailable.append(id_)
                resubmit = []
                for row in original.execute("SELECT * FROM change_requests ORDER BY id"):
                    ident(row["requester_id"])
                    ident(row["item_id"])
                    datetime.fromisoformat(row["created_at"])
                    parse(row["payload"], dict)
                    parse(row["summary"], list)
                    if row["blob"]:
                        referenced.add(row["blob"])
                        if row["status"] == "pending":
                            required.add(row["blob"])
                    if row["status"] == "pending":
                        resubmit.append(row["id"])

                missing = []
                copied = 0
                for name in sorted(referenced):
                    match = BLOB_NAME.fullmatch(name)
                    if not match:
                        raise ValueError("Invalid referenced artwork blob name.")
                    blob = photos / name
                    if blob.is_symlink() or (blob.exists() and not blob.is_file()):
                        raise ValueError("Referenced artwork blob must be a regular file.")
                    if not blob.is_file():
                        if name in required:
                            raise ValueError("The source lacks a pending artwork attachment.")
                        missing.append(name)
                        continue
                    if blob.stat().st_size > 50 * 1024 * 1024:
                        raise ValueError("Referenced artwork blob exceeds the plugin size limit.")
                    data = blob.read_bytes()
                    if hashlib.sha256(data).hexdigest() != match[1]:
                        raise ValueError("Referenced artwork blob hash does not match.")
                    (stage / "artwork-history" / name).write_bytes(data)
                    copied += 1

                with database.open("rb") as source_file:
                    fingerprint = hashlib.file_digest(source_file, "sha256").hexdigest()
                copy.execute("INSERT INTO meta(key,value) VALUES ('editor_import_fingerprint',?)", (fingerprint,))
                copy.execute("""INSERT INTO meta(key,value)
                             SELECT 'editor_legacy_request_max',COALESCE(MAX(id),0) FROM change_requests""")
                copy.execute("CREATE TABLE editor_disabled_grants(user_id TEXT PRIMARY KEY)")
                copy.executemany("INSERT INTO editor_disabled_grants(user_id) VALUES (?)", ((id_,) for id_ in withheld))
                copy.commit()
            report = {"sourceSha256": fingerprint, "auditRows": count, "disabledGrantIds": withheld,
                      "unavailableGrantIds": unavailable, "missingOptionalArtwork": len(missing), "copiedArtwork": copied,
                      "legacyRequestsNeedingResubmission": resubmit, "installed": apply}
            (stage / "import-report.json").write_text(json.dumps(report, indent=2) + "\n")
            if apply:
                os.rename(stage, target)
            return report
    finally:
        os.umask(mode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="read-only copy of stopped standalone state")
    parser.add_argument("target", type=Path, help="new metadata-editor state directory beneath Jellyfin's data root")
    parser.add_argument("--inventory", type=Path, required=True, help="private JSON exported by /MetadataEditor/admin/state")
    parser.add_argument("--apply", action="store_true", help="create the destination after validation")
    args = parser.parse_args()
    try:
        report = verified_import(args.source, args.target, args.inventory, args.apply)
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        parser.exit(1, f"Import aborted. {error}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
