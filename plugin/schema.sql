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
