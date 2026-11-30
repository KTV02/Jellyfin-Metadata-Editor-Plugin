"""Administrator CLI (run inside the container).

    docker exec jellyfin-metadata-editor jme-admin grant <jellyfin-user> --role editor
    docker exec jellyfin-metadata-editor jme-admin revoke <jellyfin-user>
    docker exec jellyfin-metadata-editor jme-admin list

Permission changes take effect on the user's next request: every request
re-reads the allowlist.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys

from .config import Config
from .jellyfin import ID_RE, Jellyfin, JellyfinError
from .store import ROLES, Store


def _actor():
    return os.environ.get("JME_ADMIN_ACTOR") or f"cli:{getpass.getuser()}"


def _jf(cfg):
    return Jellyfin(cfg.jellyfin_url, cfg.read_api_key())


def _find_user(jf, name_or_id):
    users = jf.admin_users()
    for u in users:
        if u["Id"] == name_or_id or u["Name"].casefold() == name_or_id.casefold():
            return u
    raise SystemExit(f"No Jellyfin user named {name_or_id!r}.")


def _libraries(jf, user_id, names):
    if not names:
        return []
    token_free = jf.admin_virtual_folders()
    out = []
    for n in names:
        match = [v for v in token_free if v.get("ItemId") == n or v.get("Name", "").casefold() == n.casefold()]
        if not match:
            raise SystemExit(f"No library named {n!r}.")
        out.append(match[0]["ItemId"])
    return out


def cmd_grant(args, cfg, store):
    jf = _jf(cfg)
    user = _find_user(jf, args.user)
    policy = user.get("Policy") or {}
    if policy.get("IsDisabled"):
        raise SystemExit("This Jellyfin user is disabled.")
    libs = _libraries(jf, user["Id"], args.library)
    existing = store.get_grant(user["Id"])
    store.upsert_grant(user_id=user["Id"], username=user["Name"], role=args.role,
                       review_required=args.review_required, library_ids=libs,
                       tailscale_logins=args.tailscale_login, granted_by=_actor(), note=args.note or "")
    store.audit(category="admin", action="grant_updated" if existing else "grant_created", outcome="applied",
                user_id=user["Id"], username=user["Name"],
                before={k: existing[k] for k in ("role", "review_required", "library_ids", "tailscale_logins")} if existing else None,
                after={"role": args.role, "review_required": args.review_required, "library_ids": libs,
                       "tailscale_logins": sorted({t.casefold() for t in args.tailscale_login})},
                detail=json.dumps({"by": _actor(), "jellyfin_admin": bool(policy.get("IsAdministrator"))}))
    print(f"Granted {args.role} to {user['Name']}"
          + (" (changes need review)" if args.review_required else "")
          + (f", limited to {len(libs)} libraries" if libs else "")
          + (f", only from tailnet identity {', '.join(args.tailscale_login)}" if args.tailscale_login else "") + ".")


def cmd_revoke(args, cfg, store):
    grant = None
    if ID_RE.fullmatch(args.user):
        grant = store.get_grant(args.user)
    grant = grant or store.find_grant_by_name(args.user)
    if grant is None:
        raise SystemExit(f"{args.user!r} has no grant.")
    store.revoke_grant(grant["user_id"])
    store.audit(category="admin", action="grant_revoked", outcome="applied", user_id=grant["user_id"],
                username=grant["username"], before={"role": grant["role"]}, detail=json.dumps({"by": _actor()}))
    print(f"Revoked access for {grant['username']}. Active sessions end on their next request.")


def cmd_list(args, cfg, store):
    grants = store.list_grants()
    if args.json:
        print(json.dumps(grants, indent=2))
        return
    if not grants:
        print("No users are authorized.")
    for g in grants:
        extra = []
        if g["review_required"]:
            extra.append("review required")
        if g["library_ids"]:
            extra.append(f"{len(g['library_ids'])} libraries")
        if g["tailscale_logins"]:
            extra.append("tailnet: " + ",".join(g["tailscale_logins"]))
        print(f"{g['username']:<24} {g['role']:<9} {g['user_id']}  {'; '.join(extra)}")


def cmd_users(args, cfg, store):
    jf = _jf(cfg)
    grants = {g["user_id"]: g for g in store.list_grants()}
    for u in sorted(jf.admin_users(), key=lambda u: u["Name"].casefold()):
        pol = u.get("Policy") or {}
        flags = [f for f, on in (("admin", pol.get("IsAdministrator")), ("disabled", pol.get("IsDisabled"))) if on]
        role = grants.get(u["Id"], {}).get("role", "-")
        print(f"{u['Name']:<24} editor-role={role:<9} {' '.join(flags)}")


def cmd_libraries(args, cfg, store):
    jf = _jf(cfg)
    for v in jf.admin_virtual_folders():
        print(f"{v.get('Name'):<24} {v.get('CollectionType') or '-':<10} {v.get('ItemId')}")


def cmd_audit(args, cfg, store):
    rows = store.recent(category=args.category, limit=args.limit)
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return
    for r in reversed(rows):
        what = r["item_name"] or ""
        fields = ",".join(r["fields"] or []) if isinstance(r["fields"], list) else ""
        print(f"#{r['id']:<6} {r['ts']} {r['action']:<20} {r['outcome']:<16} {r['username'] or '-':<16} {what} {fields}")


def cmd_verify(args, cfg, store):
    ok, bad, count = store.verify_chain()
    if ok:
        print(f"Audit chain intact ({count} entries).")
        return
    print(f"Audit chain broken at entry #{bad} after {count} valid entries.")
    sys.exit(1)


def cmd_purge(args, cfg, store):
    removed = store.purge(change_days=cfg.audit_retention_days, security_days=cfg.security_retention_days,
                          artwork_max_bytes=cfg.artwork_history_max_bytes)
    print(f"Removed {removed} expired audit entries.")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="jme-admin", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("grant", help="grant or change a user's role")
    g.add_argument("user", help="Jellyfin user name or ID")
    g.add_argument("--role", choices=ROLES, required=True)
    g.add_argument("--review-required", action="store_true", help="queue all changes for a reviewer")
    g.add_argument("--library", action="append", default=[], help="restrict to a library (repeatable)")
    g.add_argument("--tailscale-login", action="append", default=[],
                   help="only allow from this tailnet login (repeatable)")
    g.add_argument("--note", default="")
    g.set_defaults(fn=cmd_grant)
    r = sub.add_parser("revoke", help="remove a user's access")
    r.add_argument("user")
    r.set_defaults(fn=cmd_revoke)
    ls = sub.add_parser("list", help="show authorized users")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(fn=cmd_list)
    sub.add_parser("jellyfin-users", help="show Jellyfin users and their editor role").set_defaults(fn=cmd_users)
    sub.add_parser("libraries", help="show Jellyfin libraries").set_defaults(fn=cmd_libraries)
    a = sub.add_parser("audit", help="show recent audit entries")
    a.add_argument("--category", choices=("change", "security", "admin"), default="change")
    a.add_argument("--limit", type=int, default=50)
    a.add_argument("--json", action="store_true")
    a.set_defaults(fn=cmd_audit)
    sub.add_parser("verify-audit", help="check the audit hash chain").set_defaults(fn=cmd_verify)
    sub.add_parser("purge", help="apply the retention policy now").set_defaults(fn=cmd_purge)
    args = parser.parse_args(argv)
    cfg = Config.from_env()
    store = Store(cfg.data_dir)
    try:
        args.fn(args, cfg, store)
    except JellyfinError as exc:
        raise SystemExit(f"Jellyfin request failed (HTTP {exc.status}).")
    finally:
        store.close()


if __name__ == "__main__":
    main()
