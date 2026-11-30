"""End-to-end security and behaviour tests against a fake Jellyfin."""
from __future__ import annotations

import http.client
import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakejf import (API_KEY, EPISODE, LIB_MOVIES, LIB_SECRET, MOVIE, SECRET_MOVIE, SEASON, SERIES,  # noqa: E402
                    U_EDITOR, U_OUTSIDER, U_REVIEWER, U_VIEWER, FakeJellyfin)
from jme.config import Config  # noqa: E402
from jme.jellyfin import Jellyfin  # noqa: E402
from jme.server import make_server  # noqa: E402
from jme.service import Service  # noqa: E402
from jme.sessions import SessionStore  # noqa: E402
from jme.store import Store  # noqa: E402

ORIGIN = "https://editor.test:8443"
HOST = "editor.test:8443"


def png(w=200, h=300, text=b""):
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\x10\x20\x30" * w for _ in range(h))
    extra = chunk(b"tEXt", text) if text else b""
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + extra
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class Client:
    def __init__(self, port, identity="editor@example.com"):
        self.port, self.identity, self.cookie, self.csrf = port, identity, None, None
        self.bodies = []

    def req(self, method, path, body=None, *, headers=None, raw=None, ctype=None, origin=ORIGIN, host=HOST,
            csrf=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Host": host}
        if self.identity:
            hdrs["Tailscale-User-Login"] = self.identity
        if origin and method == "POST":
            hdrs["Origin"] = origin
        if self.cookie:
            hdrs["Cookie"] = self.cookie
        if csrf and self.csrf:
            hdrs["X-CSRF-Token"] = self.csrf
        payload = None
        if raw is not None:
            payload, hdrs["Content-Type"] = raw, ctype
        elif body is not None:
            payload, hdrs["Content-Type"] = json.dumps(body).encode(), "application/json"
        elif method == "POST":
            payload, hdrs["Content-Type"] = b"{}", "application/json"
        hdrs.update(headers or {})
        conn.request(method, path, body=payload, headers=hdrs)
        res = conn.getresponse()
        data = res.read()
        self.bodies.append(data)
        cookie = res.getheader("Set-Cookie")
        if cookie:
            value = cookie.split(";")[0]
            self.cookie = None if value.endswith("=") else value
        conn.close()
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = data
        return res.status, parsed, res

    def login(self, user, password=None):
        st, body, _ = self.req("POST", "/api/login", {"username": user, "password": password or user + "-pw"},
                               headers={"X-Requested-With": "jme"})
        if st == 200:
            self.csrf = body["csrf"]
        return st, body


class Base(unittest.TestCase):
    review_ops = ""
    extra_env: dict = {}

    def setUp(self):
        for k in ("JME_REQUIRE_TAILSCALE_IDENTITY", "JME_TRUST_PROXY_HEADERS"):
            os.environ.pop(k, None)
        os.environ.update(self.extra_env)
        self.jf = FakeJellyfin()
        self.tmp = tempfile.TemporaryDirectory()
        keyfile = Path(self.tmp.name) / "key"
        keyfile.write_text(API_KEY)
        os.environ.update({"JME_PUBLIC_ORIGIN": ORIGIN, "JME_JELLYFIN_URL": self.jf.url,
                           "JME_API_KEY_FILE": str(keyfile), "JME_DATA_DIR": self.tmp.name + "/data",
                           "JME_JELLYFIN_PUBLIC_URL": "https://jf.test", "JME_REVIEW_REQUIRED_OPERATIONS": self.review_ops,
                           "JME_BULK_MAX_EPISODES": "5", "JME_BULK_COOLDOWN_SECONDS": "600"})
        self.cfg = Config.from_env()
        self.cfg = type(self.cfg)(**{**self.cfg.__dict__, "login_min_seconds": 0.0, "listen_port": 0})
        self.store = Store(self.cfg.data_dir)
        self.svc = Service(self.cfg, Jellyfin(self.cfg.jellyfin_url, API_KEY), self.store,
                           SessionStore(3600, 43200), lambda *a, **k: None)
        self.server, self.app = make_server(self.cfg, self.svc)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.store.upsert_grant(user_id=U_EDITOR, username="editor", role="editor")
        self.store.upsert_grant(user_id=U_VIEWER, username="viewer", role="viewer")
        self.store.upsert_grant(user_id=U_REVIEWER, username="reviewer", role="reviewer")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.jf.close()
        self.store.close()
        self.tmp.cleanup()

    def client(self, user=None, identity=None):
        c = Client(self.port, identity or f"{user or 'anon'}@example.com")
        if user:
            st, body = c.login(user)
            self.assertEqual(st, 200, body)
        return c

    def assert_no_secret(self, *clients):
        for c in clients:
            for b in c.bodies:
                self.assertNotIn(API_KEY.encode(), b)
                for tok in self.jf.state["tokens"]:
                    self.assertNotIn(tok.encode(), b)


class AuthTests(Base):
    def test_authorized_user_can_log_in_and_see_session(self):
        c = self.client("editor")
        st, body, _ = c.req("GET", "/api/session")
        self.assertEqual((st, body["role"], body["user"]), (200, "editor", "editor"))
        self.assertIn("__Host-jme=", c.cookie)

    def test_cookie_flags(self):
        c = Client(self.port)
        _, _, res = c.req("POST", "/api/login", {"username": "editor", "password": "editor-pw"},
                          headers={"X-Requested-With": "jme"})
        cookie = res.getheader("Set-Cookie")
        for flag in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, cookie)

    @patch("jme.service.time", wraps=time)
    def test_non_allowlisted_user_rejected_without_authenticating_to_jellyfin(self, clock):
        clock.monotonic.return_value = 1.0
        c = Client(self.port, "outsider@example.com")
        st, body = c.login("outsider")
        self.assertEqual(st, 401)
        self.assertFalse(self.jf.calls("POST", "/Users/AuthenticateByName"))
        sec = self.store.recent(category="security")
        self.assertEqual(sec[0]["action"], "login_failed")
        self.assertEqual(sec[0]["username"], "outsider")
        self.assertIn("not_allowlisted", sec[0]["detail"])

    def test_unknown_username_is_not_recorded(self):
        Client(self.port).login("hunter2-password-typed-here")
        sec = self.store.recent(category="security")
        self.assertEqual(sec[0]["username"], "<unknown>")

    def test_wrong_password_and_generic_message(self):
        c = Client(self.port)
        st, body = c.login("editor", "wrong")
        st2, body2 = Client(self.port).login("outsider")
        self.assertEqual((st, st2), (401, 401))
        self.assertEqual(body["message"], body2["message"])

    def test_lockout_guard_prevents_locking_jellyfin_account(self):
        for _ in range(2):
            Client(self.port).login("editor", "wrong")
        self.assertEqual(self.jf.state["users"][U_EDITOR]["Policy"]["InvalidLoginAttemptCount"], 2)
        st, body = Client(self.port).login("editor", "wrong")
        self.assertEqual(st, 401)
        self.assertIn("Jellyfin directly", body["message"])
        self.assertEqual(self.jf.state["users"][U_EDITOR]["Policy"]["InvalidLoginAttemptCount"], 2)

    def test_brute_force_rate_limit(self):
        self.jf.state["users"][U_EDITOR]["Policy"]["LoginAttemptsBeforeLockout"] = 1000
        codes = [Client(self.port).login("editor", "wrong")[0] for _ in range(7)]
        self.assertIn(429, codes)
        self.assertEqual(codes[:5], [401] * 5)

    def test_identity_required(self):
        c = Client(self.port, identity=None)
        st, body = c.login("editor")
        self.assertEqual((st, body["error"]), (403, "identity_required"))
        st, _, _ = c.req("GET", "/api/libraries")
        self.assertEqual(st, 403)

    def test_session_bound_to_tailscale_identity(self):
        c = self.client("editor")
        c.identity = "someone-else@example.com"
        st, _, _ = c.req("GET", "/api/libraries")
        self.assertEqual(st, 401)
        c.identity = "editor@example.com"
        st, _, _ = c.req("GET", "/api/libraries")
        self.assertEqual(st, 401, "session must be destroyed after an identity mismatch")

    def test_grant_restricted_to_tailscale_login(self):
        self.store.upsert_grant(user_id=U_EDITOR, username="editor", role="editor", tailscale_logins=["alice@example.com"])
        self.assertEqual(Client(self.port, "mallory@example.com").login("editor")[0], 401)
        self.assertEqual(Client(self.port, "alice@example.com").login("editor")[0], 200)

    def test_revocation_takes_effect_on_next_request(self):
        c = self.client("editor")
        self.assertEqual(c.req("GET", "/api/libraries")[0], 200)
        self.store.revoke_grant(U_EDITOR)
        st, body, _ = c.req("GET", "/api/libraries")
        self.assertEqual(st, 401)
        self.assertTrue(self.jf.calls("POST", "/Sessions/Logout"))
        self.assertEqual(c.req("GET", "/api/libraries")[0], 401)

    def test_role_downgrade_is_immediate(self):
        c = self.client("editor")
        self.store.upsert_grant(user_id=U_EDITOR, username="editor", role="viewer")
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Name": {"from": "Test Movie", "to": "X"}}})
        self.assertEqual(st, 403)

    def test_disabled_jellyfin_user_session_ends(self):
        c = self.client("editor")
        self.jf.state["users"][U_EDITOR]["Policy"]["IsDisabled"] = True
        for s in self.svc.sessions.all():
            s.last_validated -= self.cfg.token_revalidate_seconds + 1
        self.assertEqual(c.req("GET", "/api/libraries")[0], 401)
        self.assertFalse(self.svc.sessions.all())

    def test_logout_ends_jellyfin_session(self):
        c = self.client("editor")
        self.assertEqual(len(self.jf.state["tokens"]), 1)
        self.assertEqual(c.req("POST", "/api/logout")[0], 200)
        self.assertEqual(self.jf.state["tokens"], {})
        self.assertEqual(c.req("GET", "/api/libraries")[0], 401)

    def test_session_expiry(self):
        c = self.client("editor")
        for s in self.svc.sessions.all():
            s.last_seen -= 4000
        self.assertEqual(c.req("GET", "/api/libraries")[0], 401)


class RequestHardeningTests(Base):
    def test_csrf_token_required(self):
        c = self.client("editor")
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Name": {"to": "X"}}}, csrf=False)
        self.assertEqual((st, body["error"]), (403, "csrf"))

    def test_cross_origin_rejected(self):
        c = self.client("editor")
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Name": {"to": "X"}}},
                         origin="https://evil.example")
        self.assertEqual(st, 403)
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Name": {"to": "X"}}},
                         headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)

    def test_login_requires_custom_header_and_origin(self):
        c = Client(self.port)
        st, _, _ = c.req("POST", "/api/login", {"username": "editor", "password": "editor-pw"})
        self.assertEqual(st, 403)
        st, _, _ = c.req("POST", "/api/login", {"username": "editor", "password": "editor-pw"},
                         headers={"X-Requested-With": "jme"}, origin="https://evil.example")
        self.assertEqual(st, 403)

    def test_wrong_host_rejected(self):
        c = self.client("editor")
        self.assertEqual(c.req("GET", "/api/libraries", host="evil.example")[0], 421)

    def test_forwarded_host_only_in_socket_mode(self):
        c = self.client("editor")
        st, _, _ = c.req("GET", "/api/libraries", host="localhost", headers={"X-Forwarded-Host": HOST})
        self.assertEqual(st, 421, "TCP test mode must not trust X-Forwarded-Host")
        self.svc.cfg = self.app.cfg = type(self.cfg)(**{**self.cfg.__dict__, "socket_path": "/unused"})
        st, _, _ = c.req("GET", "/api/libraries", host="localhost", headers={"X-Forwarded-Host": HOST})
        self.assertEqual(st, 200)
        st, _, _ = c.req("GET", "/api/libraries", host="localhost", headers={"X-Forwarded-Host": "evil.example"})
        self.assertEqual(st, 421)

    def test_security_headers(self):
        c = Client(self.port)
        st, _, res = c.req("GET", "/")
        self.assertEqual(st, 200)
        csp = res.getheader("Content-Security-Policy")
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(res.getheader("Cross-Origin-Resource-Policy"), "same-origin")

    def test_start_page_probe_icon_is_same_site(self):
        # The start page (another port, same host) probes /icon.svg with a
        # no-cors fetch; only that asset is readable same-site.
        c = Client(self.port)
        st, _, res = c.req("GET", "/icon.svg")
        self.assertEqual(st, 200)
        self.assertEqual(res.getheader("Cross-Origin-Resource-Policy"), "same-site")
        for path in ("/app.js", "/healthz"):
            st, _, res = c.req("GET", path)
            self.assertEqual(res.getheader("Cross-Origin-Resource-Policy"), "same-origin", path)

    def test_no_generic_proxy(self):
        c = self.client("editor")
        for path in ("/Users", "/api/Users", "/api/items/../../Users", "/api/System/Configuration",
                     "/api/items/" + MOVIE + "/Download", "/api/library/refresh"):
            self.assertIn(c.req("GET", path)[0], (400, 404), path)
        for path in ("/api/Auth/Keys", "/api/users/new", f"/api/items/{MOVIE}/delete",
                     f"/api/items/{MOVIE}/images/Primary/../../delete"):
            self.assertIn(c.req("POST", path)[0], (400, 404), path)
        self.assertEqual(c.req("DELETE", f"/api/items/{MOVIE}")[0], 405)
        self.assertFalse([r for r in self.jf.state["requests"] if r[0] == "DELETE" and r[1] == f"/Items/{MOVIE}"])

    def test_rejected_body_does_not_desync_keepalive(self):
        c = self.client("editor")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        base = {"Host": HOST, "Tailscale-User-Login": c.identity, "Cookie": c.cookie, "Content-Type": "application/json"}
        for path, extra in (("/api/users/new", {"Origin": ORIGIN}),
                            (f"/api/items/{MOVIE}/update", {"Origin": "https://evil.example"}),
                            (f"/api/items/{MOVIE}/update", {"Origin": ORIGIN})):  # no CSRF token
            conn.request("POST", path, body=b'{"smuggled": "GET /api/libraries HTTP/1.1"}', headers={**base, **extra})
            res = conn.getresponse()
            res.read()
            self.assertIn(res.status, (403, 404))
            self.assertEqual(res.getheader("Connection"), "close")
            conn.close()
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/libraries", headers=base)
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()

    def test_invalid_json_and_oversize_body(self):
        c = self.client("editor")
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/update", raw=b"{bad", ctype="application/json")
        self.assertEqual(st, 400)
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/update", raw=b'{"a":1,"a":2}', ctype="application/json")
        self.assertEqual(st, 400)
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/update", raw=b"x" * 70000, ctype="application/json")
        self.assertEqual(st, 413)
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/update", raw=b"{}", ctype="text/plain")
        self.assertEqual(st, 415)

    def test_api_key_and_tokens_never_reach_browser(self):
        c = self.client("editor")
        c.req("GET", "/api/libraries")
        c.req("GET", f"/api/items/{MOVIE}")
        c.req("GET", f"/api/items?library={LIB_MOVIES}")
        c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Overview": {"to": "x"}}})
        c.req("GET", f"/api/items/{MOVIE}/history")
        self.assert_no_secret(c)
        for f in ("index.html", "app.js"):
            self.assertNotIn(API_KEY, (Path(__file__).parents[1] / "app/static" / f).read_text())


class AccessTests(Base):
    def test_item_in_inaccessible_library_is_not_found(self):
        c = self.client("editor")
        self.assertEqual(c.req("GET", f"/api/items/{SECRET_MOVIE}")[0], 404)
        st, _, _ = c.req("POST", f"/api/items/{SECRET_MOVIE}/update", {"changes": {"Name": {"to": "pwned"}}})
        self.assertEqual(st, 404)
        self.assertEqual(c.req("POST", f"/api/items/{SECRET_MOVIE}/refresh", {"full": True, "replaceImages": False})[0], 404)
        self.assertEqual(c.req("GET", f"/api/items/{SECRET_MOVIE}/image/Primary")[0], 404)
        self.assertEqual(self.jf.state["items"][SECRET_MOVIE]["Name"], "Secret Movie")
        self.assertFalse(self.jf.calls("POST", f"/Items/{SECRET_MOVIE}"))
        self.assertTrue(any(r["action"] == "item_access_denied" for r in self.store.recent(category="security")))

    def test_grant_library_restriction(self):
        self.store.upsert_grant(user_id=U_EDITOR, username="editor", role="editor", library_ids=[LIB_MOVIES])
        c = self.client("editor")
        self.assertEqual(c.req("GET", f"/api/items/{MOVIE}")[0], 200)
        self.assertEqual(c.req("GET", f"/api/items/{EPISODE}")[0], 404)
        _, libs, _ = c.req("GET", "/api/libraries")
        self.assertEqual([l["id"] for l in libs["libraries"]], [LIB_MOVIES])

    def test_search_only_returns_visible_items(self):
        c = self.client("editor")
        _, body, _ = c.req("GET", "/api/items?search=movie&types=Movie")
        self.assertEqual({i["id"] for i in body["items"]}, {MOVIE})

    def test_viewer_cannot_write(self):
        c = self.client("viewer")
        self.assertEqual(c.req("GET", f"/api/items/{MOVIE}")[0], 200)
        for path, body in ((f"/api/items/{MOVIE}/update", {"changes": {"Name": {"to": "x"}}}),
                           (f"/api/items/{MOVIE}/refresh", {"full": False, "replaceImages": False}),
                           (f"/api/items/{MOVIE}/identify/search", {"name": "x"})):
            self.assertEqual(c.req("POST", path, body)[0], 403, path)
        self.assertFalse(self.jf.calls("POST", f"/Items/{MOVIE}"))

    def test_invalid_item_id(self):
        c = self.client("editor")
        self.assertEqual(c.req("GET", "/api/items/../../etc")[0], 404)
        self.assertEqual(c.req("GET", "/api/items/" + "Z" * 32)[0], 404)


class EditTests(Base):
    def test_update_changes_only_allowlisted_field(self):
        c = self.client("editor")
        _, view, _ = c.req("GET", f"/api/items/{MOVIE}")
        self.assertNotIn("Path", json.dumps(view))
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/update",
                            {"changes": {"Name": {"from": view["values"]["Name"], "to": "Corrected"},
                                         "ProviderIds.Imdb": {"from": "tt0000001", "to": "tt0133093"},
                                         "Genres": {"from": ["Drama"], "to": ["Drama", "Sci-Fi"]}}})
        self.assertEqual(st, 200, body)
        self.assertEqual(body["status"], "applied")
        posted = json.loads(self.jf.calls("POST", f"/Items/{MOVIE}")[-1][4])
        self.assertIsNone(posted["People"])  # untouched collections are sent as null
        self.assertIsNone(posted["Studios"])
        self.assertEqual(posted["Path"], "/fixture/media/movies/x.mkv")  # passed through unchanged
        item = self.jf.state["items"][MOVIE]
        self.assertEqual(item["Name"], "Corrected")
        self.assertEqual(item["ProviderIds"], {"Imdb": "tt0133093", "Tmdb": "11", "Custom": "keep"})
        self.assertEqual(item["People"], [{"Name": "Actor A", "Type": "Actor"}])
        self.assertEqual(item["OfficialRating"], "PG-13")
        self.assertEqual(item["Overview"], "Original overview")
        audit = self.store.item_history(MOVIE)[0]
        self.assertEqual(audit["username"], "editor")
        self.assertEqual(audit["before"]["Name"], "Test Movie")
        self.assertEqual(audit["after"]["Name"], "Corrected")
        self.assertEqual(set(audit["fields"]), {"Name", "ProviderIds.Imdb", "Genres"})
        self.assertEqual(audit["item_id"], MOVIE)
        self.assertEqual(self.store.verify_chain()[0], True)

    def test_mass_assignment_rejected(self):
        c = self.client("editor")
        for field in ("Path", "OfficialRating", "People", "IsAdministrator", "ProviderIds", "ProviderIds.Custom",
                      "ParentId", "__proto__"):
            st, body, _ = c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {field: {"to": "x"}}})
            self.assertEqual(st, 400, field)
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"IndexNumber": {"to": 3}}})
        self.assertEqual(st, 400, "episode numbers are not editable on movies")
        self.assertFalse(self.jf.calls("POST", f"/Items/{MOVIE}"))

    def test_invalid_values_rejected(self):
        c = self.client("editor")
        bad = {"CommunityRating": 11, "PremiereDate": "2020-13-01", "ProductionYear": "abc",
               "ProviderIds.Imdb": "123", "ProviderIds.Tmdb": "1; DROP", "Name": "",
               "Overview": "x" * 20001, "Genres": ["a" * 101], "OriginalTitle": "bad\x00null",
               "LockedFields": ["Everything"], "LockData": "yes"}
        for field, value in bad.items():
            st, body, _ = c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {field: {"to": value}}})
            self.assertEqual(st, 400, (field, body))

    def test_episode_numbers_can_be_corrected(self):
        c = self.client("editor")
        _, view, _ = c.req("GET", f"/api/items/{EPISODE}")
        self.assertIn("IndexNumber", view["order"])
        self.assertIn("ParentIndexNumber", view["order"])
        st, prev, _ = c.req("POST", f"/api/items/{EPISODE}/preview",
                            {"changes": {"IndexNumber": {"from": 2, "to": 1}}})
        self.assertEqual(st, 200)
        self.assertTrue(any("lock" in w.lower() for w in prev["warnings"]))
        st, body, _ = c.req("POST", f"/api/items/{EPISODE}/update",
                            {"changes": {"IndexNumber": {"from": 2, "to": 1}, "LockData": {"from": False, "to": True}}})
        self.assertEqual((st, body["status"]), (200, "applied"))
        self.assertEqual(self.jf.state["items"][EPISODE]["IndexNumber"], 1)
        self.assertTrue(self.jf.state["items"][EPISODE]["LockData"])

    def test_preview_does_not_write(self):
        c = self.client("editor")
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/preview", {"changes": {"Name": {"from": "Test Movie", "to": "New"}}})
        self.assertEqual(st, 200)
        self.assertEqual(body["diff"], [{"field": "Name", "label": "Title", "from": "Test Movie", "to": "New"}])
        self.assertFalse(self.jf.calls("POST", f"/Items/{MOVIE}"))

    def test_concurrent_edit_conflict(self):
        c = self.client("editor")
        self.jf.state["items"][MOVIE]["Name"] = "Changed elsewhere"
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Name": {"from": "Test Movie", "to": "Mine"}}})
        self.assertEqual((st, body["error"]), (409, "conflict"))
        self.assertEqual(self.jf.state["items"][MOVIE]["Name"], "Changed elsewhere")

    def test_revert(self):
        c = self.client("editor")
        c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Overview": {"from": "Original overview", "to": "Wrong"}}})
        audit_id = self.store.item_history(MOVIE)[0]["id"]
        st, body, _ = c.req("POST", f"/api/history/{audit_id}/revert", {"confirm": True})
        self.assertEqual((st, body["status"]), (200, "applied"))
        self.assertEqual(self.jf.state["items"][MOVIE]["Overview"], "Original overview")
        st, _, _ = c.req("POST", f"/api/history/{audit_id}/revert", {"confirm": True})
        self.assertEqual(st, 409)

    def test_failed_update_is_audited(self):
        c = self.client("editor")
        self.jf.state["fail_update"] = True
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Overview": {"to": "x"}}})
        self.assertEqual(st, 502)
        self.assertEqual(self.store.item_history(MOVIE)[0]["outcome"], "failed")

    def test_item_view_filters_unsafe_links(self):
        c = self.client("editor")
        _, view, _ = c.req("GET", f"/api/items/{MOVIE}")
        self.assertEqual([l["url"] for l in view["item"]["links"]], ["https://www.imdb.com/title/tt0000001"])


class RefreshIdentifyArtworkTests(Base):
    def test_single_refresh_never_regenerates_trickplay(self):
        c = self.client("editor")
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/refresh", {"full": True, "replaceImages": False})
        self.assertEqual((st, body["status"]), (200, "queued"))
        q = self.jf.calls("POST", f"/Items/{MOVIE}/Refresh")[-1][3]
        self.assertEqual((q["metadataRefreshMode"], q["replaceAllMetadata"], q["regenerateTrickplay"]),
                         ("FullRefresh", "true", "false"))

    def test_bulk_refresh_requires_confirmation_and_is_bounded(self):
        c = self.client("editor")
        st, body, _ = c.req("POST", f"/api/items/{SERIES}/refresh", {"full": False, "replaceImages": False})
        self.assertEqual((st, body["error"], body["episodes"]), (428, "confirmation_required", 2))
        st, body, _ = c.req("POST", f"/api/items/{SERIES}/refresh", {"full": False, "replaceImages": False, "confirm": "wrong"})
        self.assertEqual(st, 428)
        self.assertFalse(self.jf.calls("POST", f"/Items/{SERIES}/Refresh"))
        st, body, _ = c.req("POST", f"/api/items/{SERIES}/refresh", {"full": False, "replaceImages": False, "confirm": "test show"})
        self.assertEqual((st, body["status"]), (200, "queued"))
        st, body, _ = c.req("POST", f"/api/items/{SERIES}/refresh", {"full": False, "replaceImages": False, "confirm": "Test Show"})
        self.assertEqual(st, 429, "cooldown between bulk refreshes")

    def test_bulk_refresh_episode_cap(self):
        self.cfg = None
        self.svc.cfg = type(self.svc.cfg)(**{**self.svc.cfg.__dict__, "bulk_max_episodes": 1})
        c = self.client("editor")
        st, body, _ = c.req("POST", f"/api/items/{SEASON}/refresh", {"full": False, "replaceImages": False, "confirm": "Season 1"})
        self.assertEqual((st, body["error"]), (400, "too_large"))

    def test_bulk_refresh_refused_while_transcoding(self):
        self.jf.state["transcoding"] = True
        c = self.client("editor")
        st, body, _ = c.req("POST", f"/api/items/{SERIES}/refresh", {"full": False, "replaceImages": False, "confirm": "Test Show"})
        self.assertEqual((st, body["error"]), (409, "busy"))

    def test_identify_uses_only_server_side_candidates(self):
        c = self.client("editor")
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/identify/search", {"name": "Right Movie", "year": 1999})
        self.assertEqual(st, 200)
        results = body["results"]
        self.assertEqual(results[0]["image"], "https://image.tmdb.org/t/p/original/x.jpg")
        self.assertIsNone(results[1]["image"], "non-allowlisted image hosts are dropped")
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/identify/apply",
                         {"candidate": {"Name": "x", "ImageUrl": "http://169.254.169.254/"}, "replaceImages": True})
        self.assertEqual(st, 400)
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/identify/apply", {"candidate": results[1]["id"], "replaceImages": True})
        self.assertEqual(st, 200)
        sent = json.loads(self.jf.calls("POST", f"/Items/RemoteSearch/Apply/{MOVIE}")[-1][4])
        self.assertIsNone(sent["ImageUrl"])
        self.assertEqual(self.store.item_history(MOVIE)[0]["action"], "identify")

    def test_imdb_sync_looks_up_only_by_imdb_and_keeps_the_id(self):
        c = self.client("editor")
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/identify/imdb", {"imdb": " tt0133093 "})
        self.assertEqual(st, 200)
        self.assertEqual(body["imdb"], "tt0133093")
        sent = json.loads(self.jf.calls("POST", "/Items/RemoteSearch/Movie")[-1][4])
        self.assertEqual(sent["SearchInfo"], {"ProviderIds": {"Imdb": "tt0133093"}}, "no title in the lookup")
        names = [r["name"] for r in body["results"]]
        self.assertNotIn("Decoy", names, "results with another IMDb ID are dropped")
        self.assertEqual(body["results"][0]["providerIds"], {"Tmdb": "603", "Imdb": "tt0133093"})
        st, res, _ = c.req("POST", f"/api/items/{MOVIE}/identify/apply", {"candidate": body["results"][0]["id"], "replaceImages": False})
        self.assertEqual(st, 200)
        applied = json.loads(self.jf.calls("POST", f"/Items/RemoteSearch/Apply/{MOVIE}")[-1][4])
        self.assertEqual(applied["ProviderIds"], {"Tmdb": "603", "Imdb": "tt0133093"})
        entry = self.store.item_history(MOVIE)[0]
        self.assertEqual(entry["action"], "identify")
        self.assertEqual(json.loads(entry["detail"])["via"], "imdb")

    def test_imdb_sync_validation_and_scope(self):
        c = self.client("editor")
        for bad in ("", "0133093", "tt12", "tt0133093x", "https://www.imdb.com/title/tt0133093/", None, 123):
            self.assertEqual(c.req("POST", f"/api/items/{MOVIE}/identify/imdb", {"imdb": bad})[0], 400, bad)
        self.assertEqual(c.req("POST", f"/api/items/{EPISODE}/identify/imdb", {"imdb": "tt0133093"})[0], 404)
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/identify/imdb", {"imdb": "tt0000404"})
        self.assertEqual((st, body["results"]), (200, []))
        self.assertEqual(self.client("viewer").req("POST", f"/api/items/{MOVIE}/identify/imdb", {"imdb": "tt0133093"})[0], 403)

    def test_identify_not_for_episodes(self):
        c = self.client("editor")
        self.assertEqual(c.req("POST", f"/api/items/{EPISODE}/identify/search", {"name": "x"})[0], 404)

    def test_remote_image_ssrf_protection(self):
        c = self.client("editor")
        st, body, _ = c.req("GET", f"/api/items/{MOVIE}/remote-images?type=Primary")
        self.assertEqual(st, 200)
        self.assertEqual(len(body["images"]), 1, "evil.example dropped")
        st, _, _ = c.req("POST", f"/api/items/{MOVIE}/remote-images/apply", {"candidate": "https://evil.example/x.jpg"})
        self.assertEqual(st, 400)
        st, res, _ = c.req("POST", f"/api/items/{MOVIE}/remote-images/apply", {"candidate": body["images"][0]["id"]})
        self.assertEqual(st, 200)
        q = self.jf.calls("POST", f"/Items/{MOVIE}/RemoteImages/Download")[-1][3]
        self.assertEqual(q["imageUrl"], "https://image.tmdb.org/t/p/original/p1.jpg")
        entry = self.store.item_history(MOVIE)[0]
        self.assertTrue(entry["artwork_blob"], "previous poster kept for revert")

    def test_candidate_from_other_session_or_item_rejected(self):
        a, b = self.client("editor"), self.client("reviewer")
        _, body, _ = a.req("GET", f"/api/items/{MOVIE}/remote-images?type=Primary")
        cid = body["images"][0]["id"]
        self.assertEqual(b.req("POST", f"/api/items/{MOVIE}/remote-images/apply", {"candidate": cid})[0], 400)
        self.assertEqual(a.req("POST", f"/api/items/{EPISODE}/remote-images/apply", {"candidate": cid})[0], 400)

    def test_upload_validates_and_strips_metadata(self):
        c = self.client("editor")
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/images/Primary", raw=png(text=b"GPS\x0052.1,13.4"), ctype="image/png")
        self.assertEqual((st, body["status"]), (200, "applied"), body)
        stored = self.jf.state["images"][MOVIE]["Primary"][0]
        self.assertNotIn(b"tEXt", stored)
        self.assertNotIn(b"GPS", stored)
        for raw, ctype, code in ((b"<svg onload=alert(1)>", "image/svg+xml", 415),
                                 (b"GIF89a....", "image/png", 400),
                                 (png(), "image/jpeg", 400),
                                 (png(10, 10), "image/png", 400),
                                 (png()[:-12], "image/png", 400)):
            st, _, _ = c.req("POST", f"/api/items/{MOVIE}/images/Primary", raw=raw, ctype=ctype)
            self.assertEqual(st, code, ctype)
        self.assertEqual(c.req("POST", f"/api/items/{MOVIE}/images/Chapter", raw=png(), ctype="image/png")[0], 400)
        self.assertEqual(c.req("POST", f"/api/items/{MOVIE}/images/Primary?index=3", raw=png(), ctype="image/png")[0], 400)

    def test_image_delete_and_revert(self):
        c = self.client("editor")
        original = self.jf.state["images"][MOVIE]["Primary"][0]
        st, body, _ = c.req("POST", f"/api/items/{MOVIE}/images/Primary/delete", {"index": None})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.jf.state["images"][MOVIE]["Primary"], [])
        audit_id = self.store.item_history(MOVIE)[0]["id"]
        st, body, _ = c.req("POST", f"/api/history/{audit_id}/revert", {"confirm": True})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.jf.state["images"][MOVIE]["Primary"][0], original)


class ReviewWorkflowTests(Base):
    review_ops = "refresh_bulk"

    def test_per_user_review_and_approval(self):
        self.store.upsert_grant(user_id=U_EDITOR, username="editor", role="editor", review_required=True)
        ed, rv = self.client("editor"), self.client("reviewer")
        st, body, _ = ed.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Name": {"from": "Test Movie", "to": "Reviewed"}}})
        self.assertEqual((st, body["status"]), (202, "pending_review"))
        self.assertEqual(self.jf.state["items"][MOVIE]["Name"], "Test Movie")
        rid = body["requestId"]
        st, _, _ = ed.req("POST", f"/api/requests/{rid}/approve")
        self.assertEqual(st, 403, "editors cannot approve")
        _, lst, _ = rv.req("GET", "/api/requests")
        self.assertEqual([r["id"] for r in lst["requests"]], [rid])
        st, body, _ = rv.req("POST", f"/api/requests/{rid}/approve")
        self.assertEqual((st, body["status"]), (200, "applied"))
        self.assertEqual(self.jf.state["items"][MOVIE]["Name"], "Reviewed")
        entry = self.store.item_history(MOVIE)[0]
        self.assertEqual((entry["username"], json.loads(entry["detail"])["approvedBy"]), ("editor", "reviewer"))
        self.assertEqual(rv.req("POST", f"/api/requests/{rid}/approve")[0], 409, "no double approval")

    def test_reviewer_cannot_approve_own_request(self):
        rv = self.client("reviewer")
        rid = self.store.create_request(requester_id=U_REVIEWER, requester_name="reviewer", item_id=MOVIE,
                                        item_name="x", item_type="Movie", operation="update",
                                        payload={"changes": {"Name": {"to": "x"}}}, summary=[])
        self.assertEqual(rv.req("POST", f"/api/requests/{rid}/approve")[0], 403)

    def test_configured_operation_requires_review(self):
        ed = self.client("editor")
        st, body, _ = ed.req("POST", f"/api/items/{SERIES}/refresh", {"full": False, "replaceImages": False, "confirm": "Test Show"})
        self.assertEqual((st, body["status"]), (202, "pending_review"))
        self.assertFalse(self.jf.calls("POST", f"/Items/{SERIES}/Refresh"))

    @patch("jme.service.time", wraps=time)
    def test_protected_tag_change_requires_review(self, clock):
        clock.monotonic.return_value = 1.0
        ed = self.client("editor")
        st, body, _ = ed.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Tags": {"from": ["family"], "to": ["family", "Adult"]}}})
        self.assertEqual((st, body["status"]), (202, "pending_review"))
        st, body, _ = ed.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Tags": {"from": ["family"], "to": ["family", "funny"]}}})
        self.assertEqual((st, body["status"]), (200, "applied"))

    def test_revoked_requester_request_is_closed(self):
        self.store.upsert_grant(user_id=U_EDITOR, username="editor", role="editor", review_required=True)
        ed, rv = self.client("editor"), self.client("reviewer")
        _, body, _ = ed.req("POST", f"/api/items/{MOVIE}/update", {"changes": {"Name": {"to": "x"}}})
        self.store.revoke_grant(U_EDITOR)
        self.assertEqual(rv.req("POST", f"/api/requests/{body['requestId']}/approve")[0], 409)
        self.assertEqual(self.jf.state["items"][MOVIE]["Name"], "Test Movie")


class HealthTests(Base):
    def test_health_without_identity(self):
        c = Client(self.port, identity=None)
        st, body, _ = c.req("GET", "/healthz", host="localhost")
        self.assertEqual((st, body["status"]), (200, "ok"))
        st, body, _ = c.req("GET", "/healthz?deep=1", host="localhost")
        self.assertTrue(body["jellyfin"])

    def test_container_healthcheck_tcp(self):
        from jme import healthcheck
        os.environ.pop("JME_SOCKET", None)
        os.environ["JME_LISTEN_PORT"] = str(self.port)
        try:
            self.assertEqual(healthcheck.main(), 0)
        finally:
            os.environ.pop("JME_LISTEN_PORT", None)


class ReverseProxyModeTests(Base):
    """Deployments without Tailscale: identity headers must be ignored."""
    extra_env = {"JME_REQUIRE_TAILSCALE_IDENTITY": "false", "JME_TRUST_PROXY_HEADERS": "true"}

    def tearDown(self):
        super().tearDown()
        for k in self.extra_env:
            os.environ.pop(k, None)

    def test_works_without_identity(self):
        c = Client(self.port, identity=None)
        st, body = c.login("editor")
        self.assertEqual(st, 200, body)
        self.assertEqual(c.req("GET", "/api/libraries")[0], 200)

    def test_forged_tailscale_header_does_not_satisfy_a_bound_grant(self):
        self.store.upsert_grant(user_id=U_EDITOR, username="editor", role="editor",
                                tailscale_logins=["boss@example.com"])
        c = Client(self.port, identity="boss@example.com")  # header sent by the client itself
        st, _ = c.login("editor")
        self.assertEqual(st, 401)

    def test_login_limits_are_per_forwarded_client(self):
        a = Client(self.port, identity=None)
        # Different user names, so only the per-client limit (10 failures) applies.
        statuses = [a.req("POST", "/api/login", {"username": f"nobody{i}", "password": "x"},
                          headers={"X-Requested-With": "jme", "X-Forwarded-For": "203.0.113.7"})[0]
                    for i in range(12)]
        self.assertIn(429, statuses)
        st = a.req("POST", "/api/login", {"username": "somebody", "password": "x"},
                   headers={"X-Requested-With": "jme", "X-Forwarded-For": "203.0.113.7, 198.51.100.9"})[0]
        self.assertEqual(st, 401, "another client behind the same proxy is not locked out")


if __name__ == "__main__":
    unittest.main()
