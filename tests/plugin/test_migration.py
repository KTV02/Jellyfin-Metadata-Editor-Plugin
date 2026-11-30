import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from migration_data import check_sequence, seed
from import_standalone import Store, verified_import


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.source = root / "standalone"
        self.dest = root / "metadata-editor"
        self.inventory = root / "inventory.json"
        self.item = "1" * 32
        self.user = "2" * 32
        seed(self.source, self.inventory, {"editor": self.user, "reviewer": "3" * 32, "withheld": "4" * 32},
             {"visible": "5" * 32}, self.item)

    def test_report_and_atomic_import_preserve_anchor_json_and_ids(self):
        db = self.source / "editor.sqlite3"
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        report = verified_import(self.source, self.dest, self.inventory)
        self.assertFalse(self.dest.exists())
        self.assertEqual(report["sourceSha256"], before)
        self.assertEqual(report["disabledGrantIds"], [self.user, "3" * 32, "4" * 32])
        self.assertEqual(report["unavailableGrantIds"], ["4" * 32])
        self.assertEqual(report["legacyRequestsNeedingResubmission"], [1])
        report = verified_import(self.source, self.dest, self.inventory, apply=True)
        check_sequence(self.dest)
        imported = Store(str(self.dest))
        try:
            self.assertEqual(imported.verify_chain(), (True, None, 1))
            self.assertEqual(imported.get_grant(self.user)["note"], "München – 漢字 ✨")
        finally:
            imported.close()
        self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), before)
        with self.assertRaisesRegex(ValueError, "new state directory"):
            verified_import(self.source, self.dest, self.inventory, apply=True)

    def test_tampered_audit_aborts_without_activating_state(self):
        with sqlite3.connect(self.source / "editor.sqlite3") as connection:
            connection.execute("UPDATE audit SET outcome='changed'")
        with self.assertRaisesRegex(ValueError, "Audit verification"):
            verified_import(self.source, self.dest, self.inventory, apply=True)
        self.assertFalse(self.dest.exists())

    def test_missing_pending_attachment_aborts(self):
        with sqlite3.connect(self.source / "editor.sqlite3") as connection:
            connection.execute("UPDATE change_requests SET blob=?", ("a" * 64 + ".png",))
        with self.assertRaisesRegex(ValueError, "pending artwork"):
            verified_import(self.source, self.dest, self.inventory, apply=True)
        self.assertFalse(self.dest.exists())
