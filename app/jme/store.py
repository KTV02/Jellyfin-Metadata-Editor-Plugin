"""SQLite persistence: allowlist, hash-chained audit log, change requests, artwork history."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import sqlite3
import threading
from pathlib import Path

ROLES = ("viewer", "editor", "reviewer")
ROLE_RANK = {r: i for i, r in enumerate(ROLES)}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS grants(
  user_id TEXT PRIMARY KEY,
  username TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('viewer','editor','reviewer')),
  review_required INTEGER NOT NULL DEFAULT 0,
  library_ids TEXT NOT NULL DEFAULT '[]',
  tailscale_logins TEXT NOT NULL DEFAULT '[]',
  granted_at TEXT NOT NULL,
  granted_by TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS grants_username ON grants(username COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  category TEXT NOT NULL CHECK(category IN ('change','security','admin')),
  action TEXT NOT NULL,
  outcome TEXT NOT NULL,
  user_id TEXT, username TEXT, tailscale_login TEXT,
  item_id TEXT, item_name TEXT, item_type TEXT,
  fields TEXT, before TEXT, after TEXT, detail TEXT,
  request_id TEXT, change_request_id INTEGER, reverts INTEGER,
  artwork_blob TEXT,
  chain TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_item ON audit(item_id, id);
CREATE INDEX IF NOT EXISTS audit_category ON audit(category, id);
CREATE TABLE IF NOT EXISTS change_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('pending','applied','rejected','failed','conflict')),
  requester_id TEXT NOT NULL, requester_name TEXT NOT NULL,
  item_id TEXT NOT NULL, item_name TEXT, item_type TEXT,
  operation TEXT NOT NULL, payload TEXT NOT NULL, summary TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  reviewer_id TEXT, reviewer_name TEXT, reviewed_at TEXT, result TEXT,
  blob TEXT
);
CREATE INDEX IF NOT EXISTS cr_status ON change_requests(status, id);
"""

AUDIT_COLUMNS = ("ts", "category", "action", "outcome", "user_id", "username", "tailscale_login",
                 "item_id", "item_name", "item_type", "fields", "before", "after", "detail",
                 "request_id", "change_request_id", "reverts", "artwork_blob")


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _dump(value):
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True)


def _load(value):
    return None if value is None else json.loads(value)


class Store:
    def __init__(self, data_dir: str):
        self.dir = Path(data_dir)
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.blobs = self.dir / "artwork-history"
        self.blobs.mkdir(mode=0o700, exist_ok=True)
        self.path = self.dir / "editor.sqlite3"
        self._lock = threading.RLock()
        old_umask = os.umask(0o077)
        try:
            self._db = sqlite3.connect(self.path, check_same_thread=False, timeout=15,
                                       isolation_level=None)
        finally:
            os.umask(old_umask)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            # Rollback journal (not WAL) keeps the host backup's read-only
            # sqlite3 backup of this file simple and consistent.
            self._db.execute("PRAGMA journal_mode=DELETE")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript(SCHEMA)

    def close(self):
        with self._lock:
            self._db.close()

    def _q(self, sql, args=()):
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # -- grants ------------------------------------------------------------
    @staticmethod
    def _grant(row):
        if row is None:
            return None
        g = dict(row)
        g["library_ids"] = json.loads(g["library_ids"])
        g["tailscale_logins"] = json.loads(g["tailscale_logins"])
        g["review_required"] = bool(g["review_required"])
        return g

    def get_grant(self, user_id):
        rows = self._q("SELECT * FROM grants WHERE user_id=?", (user_id,))
        return self._grant(rows[0] if rows else None)

    def find_grant_by_name(self, username):
        rows = self._q("SELECT * FROM grants WHERE username=? COLLATE NOCASE", (username,))
        return self._grant(rows[0] if len(rows) == 1 else None)

    def list_grants(self):
        return [self._grant(r) for r in self._q("SELECT * FROM grants ORDER BY username COLLATE NOCASE")]

    def upsert_grant(self, *, user_id, username, role, review_required=False, library_ids=(),
                     tailscale_logins=(), granted_by="cli", note=""):
        if role not in ROLES:
            raise ValueError("invalid role")
        with self._lock:
            self._db.execute(
                "INSERT INTO grants(user_id,username,role,review_required,library_ids,tailscale_logins,granted_at,granted_by,note)"
                " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,"
                " role=excluded.role, review_required=excluded.review_required, library_ids=excluded.library_ids,"
                " tailscale_logins=excluded.tailscale_logins, granted_at=excluded.granted_at,"
                " granted_by=excluded.granted_by, note=excluded.note",
                (user_id, username, role, int(bool(review_required)), json.dumps(sorted(library_ids)),
                 json.dumps(sorted({t.casefold() for t in tailscale_logins})), now_iso(), granted_by, note))

    def rename_grant(self, user_id, username):
        with self._lock:
            self._db.execute("UPDATE grants SET username=? WHERE user_id=?", (username, user_id))

    def revoke_grant(self, user_id) -> bool:
        with self._lock:
            return self._db.execute("DELETE FROM grants WHERE user_id=?", (user_id,)).rowcount > 0

    # -- audit -------------------------------------------------------------
    def _last_chain(self):
        rows = self._db.execute("SELECT chain FROM audit ORDER BY id DESC LIMIT 1").fetchall()
        if rows:
            return rows[0][0]
        anchor = self._db.execute("SELECT value FROM meta WHERE key='chain_anchor'").fetchall()
        return anchor[0][0] if anchor else "0" * 64

    @staticmethod
    def _chain(prev, record):
        canonical = json.dumps([record.get(c) for c in AUDIT_COLUMNS], ensure_ascii=False, sort_keys=True)
        return hashlib.sha256((prev + canonical).encode()).hexdigest()

    def audit(self, *, category, action, outcome, **kw) -> int:
        unknown = set(kw) - set(AUDIT_COLUMNS)
        if unknown:
            raise ValueError("unknown audit columns")
        record = {c: None for c in AUDIT_COLUMNS}
        record.update(ts=now_iso(), category=category, action=action, outcome=outcome)
        for key in ("fields", "before", "after"):
            if key in kw:
                kw[key] = _dump(kw[key])
        record.update(kw)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                record_chain = self._chain(self._last_chain(), record)
                cur = self._db.execute(
                    f"INSERT INTO audit({','.join(AUDIT_COLUMNS)},chain) VALUES({','.join('?' * len(AUDIT_COLUMNS))},?)",
                    [record[c] for c in AUDIT_COLUMNS] + [record_chain])
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            return cur.lastrowid

    @staticmethod
    def _audit_row(row):
        d = dict(row)
        for key in ("fields", "before", "after"):
            d[key] = _load(d[key])
        return d

    def audit_entry(self, audit_id):
        rows = self._q("SELECT * FROM audit WHERE id=?", (audit_id,))
        return self._audit_row(rows[0]) if rows else None

    def item_history(self, item_id, limit=100):
        return [self._audit_row(r) for r in self._q(
            "SELECT * FROM audit WHERE item_id=? AND category='change' ORDER BY id DESC LIMIT ?",
            (item_id, limit))]

    def recent(self, *, category="change", user_id=None, limit=50, before_id=None):
        sql, args = "SELECT * FROM audit WHERE category=?", [category]
        if user_id:
            sql += " AND user_id=?"
            args.append(user_id)
        if before_id:
            sql += " AND id<?"
            args.append(before_id)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [self._audit_row(r) for r in self._q(sql, args)]

    def reverted_ids(self, ids):
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        return {r[0] for r in self._q(
            f"SELECT reverts FROM audit WHERE outcome='applied' AND reverts IN ({marks})", list(ids))}

    def verify_chain(self):
        with self._lock:
            anchor = self._db.execute("SELECT value FROM meta WHERE key='chain_anchor'").fetchall()
            prev = anchor[0][0] if anchor else "0" * 64
            count = 0
            for row in self._db.execute("SELECT * FROM audit ORDER BY id"):
                d = dict(row)
                if self._chain(prev, d) != d["chain"]:
                    return False, d["id"], count
                prev = d["chain"]
                count += 1
            return True, None, count

    def purge(self, *, change_days, security_days, artwork_max_bytes):
        cutoff_change = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=change_days)).isoformat(timespec="seconds")
        cutoff_sec = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=security_days)).isoformat(timespec="seconds")
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                # Only a prefix of the chain may be removed, so pick the newest
                # expired row whose predecessors are all expired as well.
                last = None
                for row in self._db.execute("SELECT id, ts, category, chain FROM audit ORDER BY id"):
                    limit = cutoff_sec if row["category"] == "security" else cutoff_change
                    if row["ts"] >= limit:
                        break
                    last = row
                removed = 0
                if last is not None:
                    self._db.execute("INSERT INTO meta(key,value) VALUES('chain_anchor',?) "
                                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (last["chain"],))
                    removed = self._db.execute("DELETE FROM audit WHERE id<=?", (last["id"],)).rowcount
                self._db.execute("DELETE FROM change_requests WHERE status!='pending' AND created_at<?", (cutoff_change,))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        self._purge_blobs(artwork_max_bytes)
        return removed

    # -- artwork history ---------------------------------------------------
    def save_blob(self, data: bytes, ext: str) -> str:
        if ext not in ("jpg", "png", "webp"):
            raise ValueError("bad extension")
        digest = hashlib.sha256(data).hexdigest()
        name = f"{digest}.{ext}"
        path = self.blobs / name
        if not path.exists():
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        return name

    def load_blob(self, name: str) -> bytes | None:
        if not name or "/" in name or not name.split(".")[0].isalnum():
            return None
        path = self.blobs / name
        return path.read_bytes() if path.is_file() else None

    def _purge_blobs(self, max_bytes):
        referenced = {r[0] for r in self._q("SELECT artwork_blob FROM audit WHERE artwork_blob IS NOT NULL")}
        referenced |= {r[0] for r in self._q("SELECT blob FROM change_requests WHERE blob IS NOT NULL")}
        files = sorted((p for p in self.blobs.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)
        total = 0
        for p in files:
            if p.name not in referenced:
                p.unlink(missing_ok=True)
            else:
                total += p.stat().st_size
        for p in files:
            if total <= max_bytes:
                break
            if p.exists():
                total -= p.stat().st_size
                p.unlink(missing_ok=True)

    # -- change requests -----------------------------------------------------
    def create_request(self, *, requester_id, requester_name, item_id, item_name, item_type,
                       operation, payload, summary, reason="", blob=None) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO change_requests(created_at,status,requester_id,requester_name,item_id,item_name,"
                "item_type,operation,payload,summary,reason,blob) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (now_iso(), "pending", requester_id, requester_name, item_id, item_name, item_type,
                 operation, json.dumps(payload, ensure_ascii=False), json.dumps(summary, ensure_ascii=False),
                 reason, blob))
            return cur.lastrowid

    @staticmethod
    def _request(row):
        if row is None:
            return None
        d = dict(row)
        d["payload"] = json.loads(d["payload"])
        d["summary"] = json.loads(d["summary"])
        return d

    def get_request(self, request_id):
        rows = self._q("SELECT * FROM change_requests WHERE id=?", (request_id,))
        return self._request(rows[0] if rows else None)

    def list_requests(self, status="pending", requester_id=None, limit=100):
        sql, args = "SELECT * FROM change_requests WHERE status=?", [status]
        if requester_id:
            sql += " AND requester_id=?"
            args.append(requester_id)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [self._request(r) for r in self._q(sql, args)]

    def claim_request(self, request_id, reviewer_id, reviewer_name, status, result="") -> bool:
        """Atomically move a pending request to a final status (prevents double approval)."""
        with self._lock:
            return self._db.execute(
                "UPDATE change_requests SET status=?, reviewer_id=?, reviewer_name=?, reviewed_at=?, result=? "
                "WHERE id=? AND status='pending'",
                (status, reviewer_id, reviewer_name, now_iso(), result[:2000], request_id)).rowcount == 1

    def finish_request(self, request_id, status, result=""):
        with self._lock:
            self._db.execute("UPDATE change_requests SET status=?, result=? WHERE id=?",
                             (status, result[:2000], request_id))
