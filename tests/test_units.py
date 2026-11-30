"""Unit tests: field allowlist, image parsing, audit chain."""
from __future__ import annotations

import sqlite3
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from jme import fields as F  # noqa: E402
from jme import images as IMG  # noqa: E402
from jme.store import Store  # noqa: E402


def jpeg(w=300, h=200, exif=b"Exif\x00\x00GPSDATA", tail=b""):
    seg = lambda m, d: b"\xff" + bytes([m]) + struct.pack(">H", len(d) + 2) + d
    sof = seg(0xC0, b"\x08" + struct.pack(">HH", h, w) + b"\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01")
    return (b"\xff\xd8" + seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00") + seg(0xE1, exif)
            + seg(0xFE, b"comment") + sof + seg(0xDA, b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00")
            + b"\x12\x34\x56" + b"\xff\xd9" + tail)


def webp(w=400, h=300, exif=True):
    vp8x = struct.pack("<B3x", 0x08 if exif else 0) + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
    chunks = b"VP8X" + struct.pack("<I", 10) + vp8x
    vp8 = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", w, h) + b"\x00" * 6
    chunks += b"VP8 " + struct.pack("<I", len(vp8)) + vp8
    if exif:
        chunks += b"EXIF" + struct.pack("<I", 4) + b"GPS!"
    body = b"WEBP" + chunks
    return b"RIFF" + struct.pack("<I", len(body)) + body


class FieldTests(unittest.TestCase):
    def test_types(self):
        self.assertIn("IndexNumber", F.fields_for("Episode"))
        self.assertNotIn("IndexNumber", F.fields_for("Movie"))
        self.assertNotIn("ProviderIds.Tvdb", F.fields_for("Movie"))
        self.assertNotIn("ProviderIds.Imdb", F.fields_for("Episode", {"Tvdb"}))

    def test_apply_preserves_unrelated(self):
        dto = {"Name": "A", "Path": "/x", "People": [1], "ProviderIds": {"Imdb": "tt0000001", "Other": "9"},
               "PremiereDate": "2001-01-01T00:00:00.0000000Z"}
        out = F.apply_to_dto(dto, {"ProviderIds.Imdb": None, "PremiereDate": "2002-02-02"})
        self.assertEqual(out["ProviderIds"], {"Other": "9"})
        self.assertEqual(out["Path"], "/x")
        self.assertIsNone(out["People"])
        self.assertEqual(out["PremiereDate"], "2002-02-02T00:00:00.0000000Z")
        self.assertEqual(dto["ProviderIds"]["Imdb"], "tt0000001", "input not mutated")

    def test_normalization(self):
        v = F.validate_changes("Movie", F.fields_for("Movie"), {
            "Genres": {"to": [" Drama ", "drama", "", "Sci-Fi"]}, "Name": {"to": "  Café "},
            "CommunityRating": {"to": "7.25"}})
        self.assertEqual(v["Genres"][1], ["Drama", "Sci-Fi"])
        self.assertEqual(v["Name"][1], "Café")
        self.assertEqual(v["CommunityRating"][1], 7.25)

    def test_bidi_and_control_rejected(self):
        for value in ("a‮b", "a\x07b", "line\nbreak"):
            with self.assertRaises(F.ValidationError):
                F.validate_changes("Movie", ["Name"], {"Name": {"to": value}})


class ImageTests(unittest.TestCase):
    def test_jpeg_strip(self):
        info, out = IMG.validate(jpeg(tail=b"PK\x03\x04zip-payload"), "image/jpeg", max_bytes=10 ** 6)
        self.assertEqual((info.width, info.height), (300, 200))
        self.assertNotIn(b"GPSDATA", out)
        self.assertNotIn(b"comment", out)
        self.assertNotIn(b"zip-payload", out)
        self.assertIn(b"JFIF", out)
        self.assertTrue(out.endswith(b"\xff\xd9"))

    def test_webp_strip(self):
        info, out = IMG.validate(webp(), "image/webp", max_bytes=10 ** 6)
        self.assertEqual((info.width, info.height), (400, 300))
        self.assertNotIn(b"GPS!", out)
        self.assertEqual(struct.unpack("<I", out[4:8])[0] + 8, len(out))
        self.assertEqual(out[20] & 0x08, 0)

    def test_limits(self):
        with self.assertRaises(IMG.ImageError):
            IMG.validate(jpeg(20000, 100), "image/jpeg", max_bytes=10 ** 6)
        with self.assertRaises(IMG.ImageError):
            IMG.validate(jpeg(), "image/jpeg", max_bytes=10)
        with self.assertRaises(IMG.ImageError):
            IMG.validate(jpeg()[:40], "image/jpeg", max_bytes=10 ** 6)
        with self.assertRaises(IMG.ImageError):
            IMG.validate(b"GIF89a" + b"\x00" * 100, "image/gif", max_bytes=10 ** 6)

    def test_fuzz_never_crashes(self):
        import random
        rnd = random.Random(7)
        seeds = [jpeg(), webp()]
        for _ in range(3000):
            data = bytearray(rnd.choice(seeds))
            for _ in range(rnd.randint(1, 6)):
                data[rnd.randrange(len(data))] = rnd.randrange(256)
            data = bytes(data[: rnd.randint(1, len(data))])
            try:
                IMG.validate(data, "image/jpeg" if data[:2] == b"\xff\xd8" else "image/webp", max_bytes=10 ** 6)
            except IMG.ImageError:
                pass


class AuditChainTests(unittest.TestCase):
    def test_tamper_detection_and_purge_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Store(tmp)
            for i in range(5):
                s.audit(category="change", action="update", outcome="applied", item_id=str(i), before={"Name": i})
            self.assertEqual(s.verify_chain(), (True, None, 5))
            s.close()
            db = sqlite3.connect(Path(tmp) / "editor.sqlite3")
            db.execute("UPDATE audit SET username='mallory' WHERE id=3")
            db.commit()
            db.close()
            s = Store(tmp)
            ok, bad, _ = s.verify_chain()
            self.assertEqual((ok, bad), (False, 3))
            s.close()

    def test_purge_keeps_chain_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Store(tmp)
            for i in range(4):
                s.audit(category="change", action="update", outcome="applied")
            s._db.execute("UPDATE audit SET ts='2000-01-01T00:00:00+00:00' WHERE id<=2")
            # rewriting ts invalidates those rows, but they are purged as a prefix
            removed = s.purge(change_days=30, security_days=30, artwork_max_bytes=0)
            self.assertEqual(removed, 2)
            self.assertEqual(s.verify_chain(), (True, None, 2))
            s.close()


if __name__ == "__main__":
    unittest.main()
