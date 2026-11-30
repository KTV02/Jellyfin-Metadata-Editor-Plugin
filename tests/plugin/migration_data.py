"""Create fixture state using the unchanged Python store and chain verifier."""
import json
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugin"))
from import_standalone import Store  # noqa: E402


def seed(source, inventory, users, libraries, item):
    with patch("jme.store.now_iso", return_value="2001-01-01T00:00:00+00:00"):
        store = Store(str(source))
        store.audit(category="security", action="login", outcome="success", username="Expired fixture")
    try:
        assert store.purge(change_days=1095, security_days=180, artwork_max_bytes=10_000_000) == 1
        store.upsert_grant(user_id=users["editor"], username="Editor", role="editor", review_required=True,
                           library_ids=[libraries["visible"]], granted_by="fixture", note="München – 漢字 ✨")
        store.upsert_grant(user_id=users["reviewer"], username="Reviewer", role="reviewer", granted_by="fixture")
        store.upsert_grant(user_id=users["withheld"], username="Bound", role="editor",
                           library_ids=["a" * 32], granted_by="fixture", note="Withheld fixture")
        snapshot = {"Overview": "Unicode café 雪 \"quoted\"\nSecond line"}
        store.audit(category="change", action="update", outcome="applied", user_id=users["editor"], username="Editor",
                    item_id=item, item_name="Fixture Visible", item_type="Movie", fields=["Overview"],
                    before={"Overview": None}, after=snapshot, detail=json.dumps({"reason": "München – 漢字 ✨"}, ensure_ascii=False))
        request = store.create_request(requester_id=users["editor"], requester_name="Editor", item_id=item,
                                       item_name="Fixture Visible", item_type="Movie", operation="update",
                                       payload={"changes": {"Name": {"from": "Fixture Visible", "to": "Imported edit"}}},
                                       summary=[{"field": "Name", "from": "Fixture Visible", "to": "Imported edit"}])
        assert store.verify_chain() == (True, None, 1)
        assert request == 1
    finally:
        store.close()
    inventory.write_text(json.dumps({"users": [{"id": id_, "disabled": False} for id_ in users.values()],
                                     "libraries": [{"id": id_} for id_ in libraries.values()]}))


def check_sequence(target):
    with sqlite3.connect(target / "editor.sqlite3") as connection:
        assert connection.execute("SELECT id FROM audit").fetchall() == [(2,)]
        assert connection.execute("SELECT id FROM change_requests").fetchall() == [(1,)]
        assert connection.execute("SELECT user_id FROM editor_disabled_grants").fetchall()
