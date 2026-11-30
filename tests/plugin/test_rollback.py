import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from migration_data import ROOT  # also puts the plugin tools on sys.path
from rollback import CONFIG, DLL, GUID, STATE, backup, restore


class RollbackTest(unittest.TestCase):
    def test_offline_restore_can_recover_corrupt_current_database(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            root = Path(tmp)
            data = root / "data"
            plugin = data / "plugins" / "Metadata Editor_1.0.1.0"
            plugin.mkdir(parents=True)
            (plugin / "meta.json").write_text(json.dumps({"guid": str(GUID), "version": "1.0.1.0", "status": "Active"}))
            (plugin / DLL).write_text("fixture binary")
            (data / STATE / "artwork-history").mkdir(parents=True)
            database = data / STATE / "editor.sqlite3"
            with sqlite3.connect(database) as conn:
                conn.executescript((ROOT / "plugin" / "schema.sql").read_text())
            settings = data / CONFIG
            settings.parent.mkdir()
            settings.write_text("saved settings")
            snapshot = root / "snapshot"
            backup(data, snapshot, "1.0.1.0")
            settings.write_text("current settings")
            database.write_bytes(b"corrupt fixture database")
            restore(data, snapshot, apply=False)
            self.assertEqual(settings.read_text(), "current settings")
            restore(data, snapshot, apply=True)
            self.assertEqual(settings.read_text(), "saved settings")
            previous, = data.glob(".metadata-editor-before-restore-*")
            self.assertEqual((previous / "previous" / STATE / database.name).read_bytes(), b"corrupt fixture database")
            (snapshot / "payload" / "plugin" / DLL).write_text("modified after backup")
            with self.assertRaisesRegex(ValueError, "file verification"):
                restore(data, snapshot, apply=True)


if __name__ == "__main__":
    unittest.main()
