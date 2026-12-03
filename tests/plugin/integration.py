#!/usr/bin/env python3
"""Isolated Jellyfin 12.2 plugin integration fixture. Only connects to its own loopback port."""
import argparse
import contextlib
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPConnection, HTTPSConnection
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import threading
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
import zipfile
import uuid
import zlib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugin"))
GUID = "b25fe03d-875b-4cb3-83de-b4b026207a65"
VERSION = "1.0.1.0"


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def setting(data, *names):
    for name in names:
        if name in data:
            return data[name]
    raise AssertionError(f"missing expected key: {names}")


class Fixture:
    def __init__(self, root, args):
        self.root, self.args = root, args
        self.port = free_port()
        self.tls_port = free_port()
        self.origin = f"https://127.0.0.1:{self.tls_port}"
        self.password = secrets.token_urlsafe(18)
        self.process = None
        self.base = args.base
        self.cert = None
        self.data = Path("/config") if args.official_image else root / "data"
        config = self.data / "config" if args.official_image else root / "config"
        cache = Path("/cache") if args.official_image else root / "cache"
        log = self.data / "log" if args.official_image else root / "log"
        if args.official_image:
            expected = {
                "JELLYFIN_DATA_DIR": str(self.data),
                "JELLYFIN_CONFIG_DIR": str(config),
                "JELLYFIN_CACHE_DIR": str(cache),
                "JELLYFIN_LOG_DIR": str(log),
                "JELLYFIN_WEB_DIR": "/jellyfin/jellyfin-web",
                "JELLYFIN_FFMPEG": "/usr/lib/jellyfin-ffmpeg/ffmpeg",
            }
            for name, path in expected.items():
                if os.environ.get(name) != path:
                    raise ValueError(f"Expected image default {name}={path}")
            if any(self.data.iterdir()) or any(cache.iterdir()):
                raise ValueError("Official-image fixture requires empty disposable /config and /cache mounts.")
            args.ffmpeg = expected["JELLYFIN_FFMPEG"]
            self.server = ["/jellyfin/jellyfin", "--nonetchange"]
        else:
            self.data.mkdir()
            cache.mkdir()
            self.server = [args.jellyfin, "--datadir", str(self.data), "--configdir", str(config),
                           "--cachedir", str(cache), "--logdir", str(log), "--webdir", args.web,
                           "--ffmpeg", args.ffmpeg, "--nonetchange"]
        for path in (config, log, root / "media"):
            path.mkdir()
        self.local_ca = root / "fixture.crt"
        key = root / "fixture.key"
        pfx = root / "fixture.pfx"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-keyout", str(key), "-out", str(self.local_ca), "-subj", "/CN=127.0.0.1",
                        "-addext", "subjectAltName=IP:127.0.0.1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        subprocess.run(["openssl", "pkcs12", "-export", "-inkey", str(key), "-in", str(self.local_ca),
                        "-out", str(pfx), "-passout", "pass:fixture"], check=True)
        public_key = subprocess.check_output(["openssl", "pkey", "-in", str(key), "-pubout", "-outform", "DER"])
        import base64
        import hashlib
        self.spki = base64.b64encode(hashlib.sha256(public_key).digest()).decode()
        self.tls = ssl.create_default_context(cafile=self.local_ca)
        self.proxy_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.proxy_tls.load_cert_chain(self.local_ca, key)
        (config / "network.xml").write_text(f"""<NetworkConfiguration>
          <BaseUrl>{self.base}</BaseUrl>
          <InternalHttpPort>{self.port}</InternalHttpPort>
          <PublicHttpPort>{self.port}</PublicHttpPort>
          <EnableHttps>true</EnableHttps><InternalHttpsPort>{self.tls_port}</InternalHttpsPort>
          <CertificatePath>{pfx}</CertificatePath><CertificatePassword>fixture</CertificatePassword>
          <KnownProxies><string>127.0.0.2</string></KnownProxies>
          <EnableRemoteAccess>false</EnableRemoteAccess><AutoDiscovery>false</AutoDiscovery>
          <EnableIPv6>false</EnableIPv6>
          <LocalNetworkAddresses><string>127.0.0.1</string></LocalNetworkAddresses>
        </NetworkConfiguration>""")

    def start(self):
        assert self.process is None
        env = {key: value for key, value in os.environ.items()
               if self.args.official_image or not key.startswith("JELLYFIN_")}
        env["JME_FIXTURE_GATE"] = str(self.root / "gate")
        if self.cert is not None:
            env["SSL_CERT_FILE"] = str(self.cert)
        logfile = self.root / "console.log"
        offset = logfile.stat().st_size if logfile.exists() else 0
        with logfile.open("ab") as log:
            self.process = subprocess.Popen(
                self.server,
                stdout=log, stderr=subprocess.STDOUT, cwd=self.root, env=env,
            )
        for _ in range(120):
            if self.process.poll() is not None:
                raise RuntimeError("Disposable Jellyfin exited before startup completed.")
            with logfile.open("rb") as log:
                log.seek(offset)
                if b"Core startup complete" in log.read():
                    break
            time.sleep(0.5)
        else:
            raise RuntimeError("Disposable Jellyfin did not finish startup.")
        self.until(lambda: self.call("GET", "/System/Info/Public", status=200), retries=15)
        if hasattr(self, "admin"):
            self.until(lambda: self.call("GET", "/System/Info", **self.admin), retries=15)

    def stop(self):
        if self.process:
            self.process.terminate()
            try:
                self.process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
            self.process = None

    def restart(self):
        self.stop()
        self.start()

    @staticmethod
    def until(check, retries=80):
        last = None
        for _ in range(retries):
            try:
                return check()
            except (OSError, AssertionError) as error:
                last = error
                time.sleep(0.5)
        raise AssertionError(str(last))

    def call(self, method, path, data=None, *, token=None, device=None, client=None, headers=None, status=200, plain=False, proxy=None):
        request_headers = {"Origin": proxy or self.origin, "X-Requested-With": "jme"}
        if token:
            request_headers["Authorization"] = f'MediaBrowser Client="Fixture", Device="Fixture", DeviceId="{device or "fixture"}", Version="1", Token="{token}"'
        if client:
            request_headers.update(client)
        if data is not None and not isinstance(data, bytes):
            request_headers["Content-Type"] = "application/json"
            data = json.dumps(data).encode()
        request_headers.update(headers or {})
        upstream = HTTPConnection("127.0.0.1", self.port, timeout=35) if plain else HTTPSConnection(
            "127.0.0.1", int(proxy.rsplit(":", 1)[1]) if proxy else self.tls_port, timeout=35, context=self.tls)
        with contextlib.closing(upstream) as conn:
            conn.request(method, self.base + path, data, request_headers)
            response = conn.getresponse()
            raw = response.read()
            received = response.status
            content_type = response.headers.get_content_type()
            reply = json.loads(raw) if raw and content_type in ("application/json", "application/problem+json") else raw
            # Never print response bodies. They can include fixture credentials and local paths.
            assert received in (status if isinstance(status, tuple) else (status,)), (
                f"{method} {path.split('?')[0]}: expected {status}, got {received}"
                + (f" ({reply.get('error')})" if isinstance(reply, dict) and "error" in reply else "")
            )
            return reply, response.headers

    def native_login(self, username):
        device = "fixture-" + username
        header = {"Authorization": f'MediaBrowser Client="Fixture", Device="Fixture", DeviceId="{device}", Version="1"'}
        result, _ = self.call("POST", "/Users/AuthenticateByName", {"Username": username, "Pw": self.password}, headers=header)
        return {"token": setting(result, "AccessToken", "accessToken"), "device": device}

    prefix = "/MetadataEditor"

    def editor(self, method, path, data=None, session=None, **kwargs):
        return self.call(method, self.prefix + path, data, client=session, **kwargs)

    def login(self, username, status=200, **options):
        data, headers = self.editor("POST", "/api/login", {"username": username, "password": self.password}, status=status, **options)
        if status != 200:
            return None
        cookie = headers.get("Set-Cookie", "")
        assert "secure" in cookie.lower() and "httponly" in cookie.lower() and "samesite=strict" in cookie.lower()
        assert f"path={self.base}/metadataeditor" in cookie.lower()
        assert set(data) <= {"authenticated", "user", "role", "csrf", "reviewRequired", "restrictedLibraries", "version"}
        return {"Cookie": cookie.split(";", 1)[0], "X-CSRF-Token": data["csrf"]}

    def bootstrap(self):
        self.until(lambda: self.call("GET", "/Startup/User"))
        self.call("POST", "/Startup/User", {"Name": "FixtureAdmin", "Password": self.password}, status=204)
        self.call("POST", "/Startup/Complete", status=204)
        self.admin = self.native_login("FixtureAdmin")
        self.call("POST", "/Repositories", [], status=204, **self.admin)

    def setup(self):
        self.users = {}
        for role in ("Ungrant", "Viewer", "Editor", "Reviewer", "SecondReviewer", "Bound"):
            data, _ = self.call("POST", "/Users/New", {"Name": role, "Password": self.password}, **self.admin)
            self.users[role] = setting(data, "Id", "id")

        source = self.root / "media" / "clip.mp4"
        subprocess.run([self.args.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=black:s=64x64:r=10", "-t", "1", "-c:v", "mpeg4", str(source)], check=True)
        for directory, names in [
            ("Movies A", ["Fixture Visible (2021).mp4", "Fixture Blocked (2022).mp4"]),
            ("Movies B", ["Fixture Outside (2023).mp4", "Fixture Versions/Fixture Versions - HD.mp4",
                          "Fixture Versions/Fixture Versions - SD.mp4"]),
            ("TV", ["Fixture Series (2020)/Season 01/Fixture Series S01E01.mp4",
                    "Fixture Series (2020)/Season 01/Fixture Series S01E02.mp4"]),
        ]:
            folder = self.root / "media" / directory
            for name in names:
                file = folder / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(source.read_bytes())

            fetchers = [{"Type": kind, "MetadataFetchers": ["Metadata Editor Fixture"] if kind in ("Movie", "Episode") and self.args.provider else [],
                         "ImageFetchers": []}
                        for kind in ("Movie", "Series", "Season", "Episode")]
            self.call("POST", "/Library/VirtualFolders?" + urlencode({
                "name": directory, "paths": folder, "collectionType": "tvshows" if directory == "TV" else "movies"
            }), {"LibraryOptions": {"TypeOptions": fetchers, "EnableRealtimeMonitor": False,
                                    "EnableLUFSScan": False, "SaveLocalMetadata": directory == "TV" and bool(self.args.provider),
                                    "MetadataSavers": ["Metadata Editor Fixture"] if directory == "TV" and self.args.provider else []}}, **self.admin, status=204)

        self.call("POST", "/Library/Refresh", **self.admin, status=204)

        def indexed():
            rows, _ = self.call("GET", "/Items?recursive=true&includeItemTypes=Movie,Series,Season,Episode",
                                **self.admin)
            found = setting(rows, "Items", "items")
            assert len(found) == 8, f"fixture media has not finished indexing ({len(found)} items)"
            return found

        rows = self.until(indexed, retries=32)
        self.items = {setting(item, "Name", "name"): setting(item, "Id", "id") for item in rows}
        episodes = sorted((item for item in rows if setting(item, "Type", "type") == "Episode"),
                          key=lambda item: setting(item, "IndexNumber", "indexNumber"))
        self.hidden_episode = setting(episodes[1], "Id", "id")
        self.visible_episode = setting(episodes[0], "Id", "id")
        libraries, _ = self.call("GET", "/Library/VirtualFolders", **self.admin)
        self.libraries = {setting(row, "Name", "name"): setting(row, "ItemId", "itemId") for row in libraries}

    def tag(self, item, tags):
        query = "?fields=Tags,ProviderIds,Overview,People,Genres,Studios,ProductionLocations"
        raw, _ = self.call("GET", f"/Items/{item}" + query, **self.admin)
        raw["Tags"] = tags
        self.call("POST", f"/Items/{item}", raw, **self.admin, status=204)

    def block_tag(self, username, tag):
        user, _ = self.call("GET", f"/Users/{self.users[username]}", **self.admin)
        policy = setting(user, "Policy", "policy")
        policy["BlockedTags"] = [tag]
        self.call("POST", f"/Users/{self.users[username]}/Policy", policy, **self.admin, status=204)

    def grant(self, username, role, *, review=False, libraries=(), tailnet=(), revoke=False, confirm=False, status=200):
        self.editor("POST", f"/admin/grants/{self.users[username]}", {
            "role": role, "reviewRequired": review, "libraryIds": list(libraries), "tailnetLogins": list(tailnet),
            "revoke": revoke, "note": "Synthetic fixture", "confirmPolicy": confirm
        }, status=status, **self.admin)

    def check(self):
        editor_base = self.prefix + "/"
        self.editor("GET", "/healthz?deep=1")
        index, _ = self.call("GET", editor_base)
        assert b'src="app.js"' in index and b'href="app.css"' in index
        for asset in ("app.js", "app.css", "icon.svg", "Administration/", "Administration/admin.js", "Administration/admin.css"):
            _, headers = self.call("GET", editor_base + asset)
            assert headers.get("Content-Security-Policy", "").startswith("default-src 'none'")
        self.call("GET", self.prefix, status=302)
        self.editor("GET", "/admin/state", status=(401, 403))
        self.editor("GET", "/api/items", status=401)
        self.login("Ungrant", status=401)
        self.login("Ungrant", status=403, plain=True)
        self.call("GET", editor_base, status=403, plain=True)
        self.login("FixtureAdmin", status=401)
        ordinary_token = self.native_login("Reviewer")
        self.editor("GET", "/admin/state", status=403, **ordinary_token)
        self.call("POST", "/Auth/Keys?app=Fixture", status=204, **self.admin)
        keys, _ = self.call("GET", "/Auth/Keys", **self.admin)
        api_key = setting(setting(keys, "Items", "items")[0], "AccessToken", "accessToken")
        self.editor("GET", "/admin/state", status=403, token=api_key)
        overview, _ = self.editor("GET", "/admin/state", **self.admin)
        assert overview["ready"] and overview["supported"] and overview["grants"] == []
        resource, _ = self.call("GET", "/web/ConfigurationPage?name=MetadataEditorSettings", **self.admin)
        assert b"Metadata Editor" in resource
        assert b"__plugin/MetadataEditorSettingsJs" in resource
        script, _ = self.call("GET", "/web/ConfigurationPage?name=MetadataEditorSettingsJs", **self.admin)
        assert b"MetadataEditor/admin/setup" in script
        setup, _ = self.editor("GET", "/admin/setup", **self.admin)
        assert setup["https"] and setup["supported"] and setup["ready"] and setup["grants"] == 0 and setup["peerKind"] == "loopback"
        setup, _ = self.editor("GET", "/admin/setup", plain=True, **self.admin)
        assert not setup["https"] and setup.get("forwardedProto") is None and setup["jellyfinHttps"] and setup["knownProxies"] == 1
        assert setup["peer"] == "127.0.0.1" and setup["peerTrusted"] and setup["httpsPort"] == self.tls_port
        setup, _ = self.editor("GET", "/admin/setup", plain=True, headers={"X-Forwarded-Proto": "https"}, **self.admin)
        # A trusted proxy's header is consumed by Jellyfin's forwarded-header middleware.
        assert setup["https"] and setup["origin"].startswith("https://")
        self.editor("GET", "/admin/setup", status=(401, 403), plain=True)
        self.editor("GET", "/admin/setup", status=403, plain=True, **ordinary_token)
        self.editor("GET", "/admin/setup", status=403, token=api_key)
        for page in (editor_base, editor_base + "Administration/"):
            notice, notice_headers = self.call("GET", page, status=403, plain=True)
            assert b"Metadata Editor needs HTTPS" in notice and notice_headers.get_content_type() == "text/html"
            assert b"configurationpage?name=MetadataEditorSettings" in notice

        visible = self.items["Fixture Visible"]
        blocked = self.items["Fixture Blocked"]
        outside = self.items["Fixture Outside"]
        series = self.items["Fixture Series"]
        self.tag(blocked, ["fixture-hidden"])
        self.tag(self.hidden_episode, ["fixture-hidden"])
        self.block_tag("Editor", "fixture-hidden")
        library = self.libraries["Movies A"]
        tv = self.libraries["TV"]
        self.grant("Viewer", "viewer", libraries=[library])
        self.grant("Editor", "editor", review=True, libraries=[library, tv])
        self.grant("Reviewer", "reviewer")
        self.grant("SecondReviewer", "reviewer", libraries=[self.libraries["Movies B"]])
        self.grant("Bound", "editor", tailnet=["fixture@example.invalid"])

        if self.args.chromium:
            subprocess.run(["node", str(ROOT / "tests/plugin/ui.mjs")], input=json.dumps({
                "browser": self.args.chromium, "profile": str(self.root / "browser"),
                "url": self.origin + self.base + self.prefix + "/", "nativeRoot": self.origin + self.base,
                "admin": self.admin["token"], "password": self.password, "item": visible,
                "spki": self.spki, "noSandbox": os.geteuid() == 0
            }), text=True, check=True)
            # The browser and the API fixture share a loopback address. Start the
            # API checks with a fresh request budget after the browser workflow.
            self.restart()

        self.editor("POST", "/api/login", {"username": "Bound", "password": self.password},
                    headers={"Tailscale-User-Login": "fixture@example.invalid"}, status=401)
        assert self.editor("GET", "/api/session")[0]["authenticated"] is False
        viewer = self.login("Viewer")
        editor = self.login("Editor")
        reviewer = self.login("Reviewer")
        versions = next(id_ for name, id_ in self.items.items() if name.startswith("Fixture Versions"))
        view, _ = self.editor("GET", f"/api/items/{versions}", session=reviewer)
        assert not any(view["can"][action] for action in ("edit", "refresh", "identify", "artwork")), view["can"]
        for action in ("update", "refresh", "identify/search"):
            reply, _ = self.editor("POST", f"/api/items/{versions}/{action}", {}, session=reviewer, status=409)
            assert reply["error"] == "unsupported_scope"
        second = self.login("SecondReviewer")
        self.editor("GET", "/api/session", session=editor)
        self.editor("POST", f"/api/items/{visible}/preview", {"changes": {}}, session=viewer, status=403)
        libs, _ = self.editor("GET", "/api/libraries", session=editor)
        assert {row["id"] for row in libs["libraries"]} == {library, tv}
        browse, _ = self.editor("GET", "/api/items?search=Fixture&types=Movie", session=editor)
        assert browse["total"] == 1 and [row["id"] for row in browse["items"]] == [visible]
        browse, _ = self.editor("GET", f"/api/items?library={library}&limit=1", session=editor)
        assert browse["total"] == 1 and browse["items"][0]["id"] == visible
        self.editor("GET", f"/api/items?library={self.libraries['Movies B']}", session=editor, status=404)

        for item in (blocked, outside, self.hidden_episode):
            for path in ("", "/children", "/history", "/image/Primary", "/remote-images"):
                self.editor("GET", f"/api/items/{item}" + path, session=editor, status=404)
            for path in ("/preview", "/update", "/refresh", "/identify/search", "/identify/imdb",
                         "/identify/apply", "/remote-images/apply", "/images/Primary", "/images/Primary/delete"):
                self.editor("POST", f"/api/items/{item}" + path, {}, session=editor, status=404)

        data, _ = self.editor("GET", f"/api/items/{series}/children", session=editor)
        assert len(data["items"]) == 1
        season = data["items"][0]["id"]
        data, _ = self.editor("GET", f"/api/items/{season}/children", session=editor)
        assert [episode["id"] for episode in data["items"]] == [self.visible_episode]
        self.editor("POST", f"/api/items/{series}/update", {"changes": {"Name": {"to": "Fixture renamed series"}}},
                    session=editor, status=404)
        self.editor("POST", f"/api/items/{series}/refresh", {"full": False, "replaceImages": False},
                    session=editor, status=409)
        reply, _ = self.editor("POST", f"/api/items/{series}/identify/search", {}, session=reviewer, status=409)
        assert reply["error"] == "unsupported_scope"
        self.editor("POST", f"/api/items/{season}/refresh", {"full": False, "replaceImages": False}, session=editor, status=404)

        def view(item=visible, session=editor):
            return self.editor("GET", f"/api/items/{item}", session=session)[0]

        values = view()["values"]
        assert "Name" in values and "Path" not in values
        changes = {"changes": {"Name": {"from": values["Name"], "to": "Fixture reviewed ✨"},
                               "ProductionYear": {"from": values["ProductionYear"], "to": 2024}}}
        self.editor("POST", f"/api/items/{visible}/update", changes,
                    session={**editor, "X-CSRF-Token": ""}, status=403)
        self.editor("POST", f"/api/items/{visible}/update", changes, headers={"Origin": "https://example.invalid"},
                    session=editor, status=403)
        preview, _ = self.editor("POST", f"/api/items/{visible}/preview", changes, session=editor)
        assert preview["reviewRequired"] and len(preview["diff"]) == 2 and view()["values"]["Name"] == values["Name"]
        self.editor("POST", f"/api/items/{visible}/update", {"changes": {"Path": {"to": "/unused"}}}, session=editor, status=400)
        pending, _ = self.editor("POST", f"/api/items/{visible}/update", changes, session=editor, status=202)
        request = pending["requestId"]
        self.editor("POST", f"/api/requests/{request}/approve", {}, session=editor, status=403)
        self.editor("POST", f"/api/requests/{request}/approve", {}, session=second, status=404)
        assert self.editor("GET", "/api/requests", session=second)[0]["requests"] == []
        self.restart()
        self.editor("GET", "/api/session", session=reviewer)
        assert self.editor("GET", "/api/session", session=reviewer)[0]["authenticated"] is False
        editor = self.login("Editor")
        reviewer = self.login("Reviewer")
        second = self.login("SecondReviewer")
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            decisions = [pool.submit(self.editor, "POST", f"/api/requests/{request}/approve",
                                     {"note": "fixture reviewed"}, session=reviewer, status=(200, 409, 429))
                         for _ in range(2)]
            results = [decision.result()[0] for decision in decisions]
        applied_results = [decision for decision in results if decision.get("status") == "applied"]
        assert len(applied_results) == 1
        applied = applied_results[0]
        assert applied["status"] == "applied" and view(session=reviewer)["values"]["Name"] == "Fixture reviewed ✨"
        audit = applied["auditId"]
        self.editor("POST", f"/api/requests/{request}/approve", {}, session=reviewer, status=409)
        self.editor("POST", f"/api/history/{audit}/revert", {"confirm": True}, session=reviewer)
        assert view(session=reviewer)["values"]["Name"] == values["Name"]
        self.editor("POST", f"/api/history/{audit}/revert", {"confirm": True}, session=reviewer, status=409)

        image = png()
        self.check_pending_limit(visible, editor)
        response, _ = self.editor("POST", f"/api/items/{visible}/images/Primary", image,
                                  session=editor, headers={"Content-Type": "image/png"}, status=202)
        request = response["requestId"]
        original, _ = self.editor("GET", f"/api/requests/{request}/attachment", session=reviewer)
        assert original.startswith(b"\x89PNG")
        self.editor("GET", f"/api/requests/{request}/attachment", session=second, status=404)
        self.editor("POST", f"/api/requests/{request}/approve", {}, session=reviewer)
        self.editor("GET", f"/api/requests/{request}/attachment", session=reviewer, status=404)
        poster, headers = self.editor("GET", f"/api/items/{visible}/image/Primary", session=reviewer)
        assert poster.startswith(b"\x89PNG") and headers.get_content_type() == "image/png"
        assert b"Synthetic image metadata" not in poster
        result, _ = self.editor("POST", f"/api/items/{visible}/images/Primary/delete", {}, session=reviewer)
        self.editor("GET", f"/api/items/{visible}/image/Primary", session=reviewer, status=404)
        self.editor("POST", f"/api/history/{result['auditId']}/revert", {"confirm": True}, session=reviewer)
        self.editor("GET", f"/api/items/{visible}/image/Primary", session=reviewer)
        self.editor("POST", f"/api/items/{visible}/images/Primary", image,
                    session=reviewer, headers={"Content-Type": "image/jpeg"}, status=400)

        self.grant("Editor", "editor", libraries=[library, tv])
        protected, _ = self.editor("POST", f"/api/items/{visible}/update",
            {"changes": {"Tags": {"to": ["fixture-hidden"]}}}, session=editor, status=202)
        self.editor("POST", f"/api/requests/{protected['requestId']}/reject", {}, session=editor)
        stale, _ = self.editor("POST", f"/api/items/{visible}/update", {"changes": {"Name": {"from": "Old", "to": "New"}}},
                               session=editor, status=409)
        assert stale["conflicts"] == ["Name"]
        self.grant("Editor", "editor", review=True, libraries=[library, tv])
        pending, _ = self.editor("POST", f"/api/items/{visible}/update", changes, session=editor, status=202)
        self.grant("Editor", "editor", libraries=[self.libraries["Movies B"]])
        self.editor("POST", f"/api/requests/{pending['requestId']}/approve", {}, session=reviewer, status=404)
        assert view(session=reviewer)["values"]["Name"] == values["Name"]
        if self.args.provider:
            self.check_provider(visible, season, editor, reviewer)
            reviewer = self.check_interruption(series, season, reviewer)
        self.grant("Editor", "editor", revoke=True)
        self.editor("GET", f"/api/items/{visible}", session=editor, status=401)
        self.editor("POST", "/api/logout", {}, session=reviewer)
        self.editor("GET", "/api/items", session=reviewer, status=401)

        denials, _ = self.editor("GET", "/admin/audit?category=security", **self.admin)
        denied = [event for event in denials["history"] if event["outcome"] == "denied"]
        assert denied and all(set(event["detail"]) == {"status"} and not event.get("itemId") and not event.get("user") for event in denied)
        self.check_tailnet(visible)
        verified, _ = self.editor("GET", "/admin/verify", **self.admin)
        assert verified["valid"] and verified["count"] > 12
        self.editor("POST", "/admin/purge", {}, **self.admin)
        self.state_path = self.data / "metadata-editor" / "editor.sqlite3"
        assert self.state_path.stat().st_mode & 0o777 == 0o600
        with sqlite3.connect(self.state_path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        print("PASS editor routes, scoped browse/children/history/requests, metadata preview/review/concurrency, "
              "restart, protected tags, artwork upload/delete/restore, grants, logout and audit", flush=True)

    def check_provider(self, visible, season, editor, reviewer):
        library = self.libraries["Movies A"]
        self.grant("Editor", "editor", libraries=[library])
        invalid, _ = self.editor("POST", f"/api/items/{visible}/identify/imdb", {"imdb": "not-an-id"},
                                 session=editor, status=400)
        assert invalid["error"] == "invalid"
        result, _ = self.editor("POST", f"/api/items/{visible}/identify/imdb", {"imdb": "tt9999991"}, session=editor)
        assert len(result["results"]) == 1 and result["results"][0]["providerIds"]["Imdb"] == "tt9999991"
        candidate = result["results"][0]["id"]
        self.editor("POST", f"/api/items/{visible}/identify/apply", {"candidate": candidate, "replaceImages": False},
                    session=reviewer, status=400)
        title, _ = self.editor("POST", f"/api/items/{visible}/identify/search", {"name": "Find fixture"}, session=editor)
        assert len(title["results"]) == 1 and title["results"][0]["name"] == "Title search fixture"
        request, _ = self.editor("POST", f"/api/items/{visible}/identify/apply", {"candidate": candidate, "replaceImages": False},
                                 session=editor, status=202)
        summary = self.request_summary(request["requestId"], reviewer)
        assert summary["Imdb ID"] == "tt9999991" and summary["Tmdb ID"] == "999991"
        assert summary["Replace existing primary artwork"] is False
        applied, _ = self.editor("POST", f"/api/requests/{request['requestId']}/approve", {}, session=reviewer)
        assert applied["status"] == "applied"
        after, _ = self.editor("GET", f"/api/items/{visible}", session=reviewer)
        assert after["values"]["ProviderIds.Imdb"] == "tt9999991"
        assert after["values"]["Overview"] == "Synthetic ID match"
        assert "provider tag must stay out" not in after["values"]["Tags"]
        people, _ = self.call("GET", "/Persons?searchTerm=Fixture%20Provider%20Person", **self.admin)
        assert not setting(people, "Items", "items")
        self.editor("POST", f"/api/history/{applied['auditId']}/revert", {"confirm": False}, session=reviewer, status=428)
        self.editor("POST", f"/api/history/{applied['auditId']}/revert", {"confirm": True}, session=reviewer)

        result, _ = self.editor("GET", f"/api/items/{visible}/remote-images", session=editor)
        assert result["total"] == 0 and result["images"] == []
        self.editor("POST", f"/api/items/{visible}/refresh", {"full": False, "replaceImages": False}, session=editor, status=202)
        self.grant("Editor", "editor", libraries=[library, self.libraries["TV"]])
        # The native tag policy still prevents the editor from refreshing the complete season.
        self.editor("POST", f"/api/items/{season}/refresh", {"full": False, "replaceImages": False},
                    session=editor, status=404)
        self.tag(self.hidden_episode, [])
        confirm, _ = self.editor("POST", f"/api/items/{season}/refresh", {"full": False, "replaceImages": True},
                                 session=editor, status=428)
        assert confirm["episodes"] == 2
        pending, _ = self.editor("POST", f"/api/items/{season}/refresh",
                                  {"full": False, "replaceImages": True, "confirm": confirm["confirmName"]}, session=editor, status=202)
        summary = self.request_summary(pending["requestId"], reviewer)
        assert summary["Episodes to refresh"] == 2 and summary["Replace existing primary artwork"] is True
        self.editor("POST", f"/api/requests/{pending['requestId']}/reject", {}, session=reviewer)
        print("PASS bounded provider search/identify and undo, alternate and series gates, immutable provider/episode/artwork review summary", flush=True)

    def request_summary(self, request, reviewer):
        pending, _ = self.editor("GET", "/api/requests", session=reviewer)
        row = next(row for row in pending["requests"] if row["id"] == request)
        return {line["label"]: line["to"] for line in row["summary"]}

    def settings(self, **changes):
        state, _ = self.editor("GET", "/admin/state", **self.admin)
        previous = state["settings"]
        self.editor("POST", "/admin/settings", {**previous, **changes}, **self.admin)
        return previous

    def check_pending_limit(self, visible, editor):
        self.settings(pendingArtworkMaxBytes=0)
        path = f"/api/items/{visible}/images/Primary"
        headers = {"Content-Type": "image/png"}
        denied, _ = self.editor("POST", path, png(), session=editor, headers=headers, status=409)
        assert denied["error"] == "pending_quota"
        blobs = self.data / "metadata-editor" / "artwork-history"
        assert list(blobs.iterdir()) == []
        self.settings(pendingArtworkMaxBytes=16 * 1024)
        queued, _ = self.editor("POST", path, png(), session=editor, headers=headers, status=202)
        pinned, = blobs.iterdir()
        orphan = blobs / "unreferenced-fixture.png"
        orphan.write_bytes(png())
        self.editor("POST", "/admin/purge", {}, **self.admin)
        assert pinned.exists() and not orphan.exists()
        self.editor("POST", f"/api/requests/{queued['requestId']}/reject", {}, session=editor)
        self.editor("POST", "/admin/purge", {}, **self.admin)
        assert not pinned.exists()
        print("PASS pending byte admission, retention of referenced pending artwork and orphan removal", flush=True)

    def check_tailnet(self, visible):
        state = self.data / "metadata-editor"
        original_login = "fixture@example.invalid"
        replacement_login = "another@example.invalid"
        reviewer_login = "reviewer@example.invalid"
        key = secrets.token_hex(32)
        keyfile = state / "tailnet-proxy.key"
        keyfile.touch(mode=0o600)
        keyfile.write_text(key + "\n")
        with self.proxy(key) as origin:
            self.settings(publicOrigin=origin)
            ordinary = self.login("Viewer", proxy=origin)
            self.editor("GET", "/api/libraries", session=ordinary, proxy=origin)
            self.settings(requireTailnetIdentity=True)
            self.login("Bound", status=403)
            self.proxy_identity = None
            self.login("Bound", status=401, headers={"Tailscale-User-Login": original_login}, proxy=origin)
            self.proxy_identity = original_login
            session = self.login("Bound", proxy=origin)
            self.editor("GET", "/api/libraries", session=session, status=403)
            self.editor("GET", "/api/libraries", session=session, proxy=origin)
            self.login("Reviewer", status=401, proxy=origin)
            self.proxy_identity = replacement_login
            self.editor("GET", "/api/libraries", session=session, proxy=origin, status=401)

            self.grant("Bound", "editor", review=True, tailnet=[original_login, replacement_login])
            self.grant("Reviewer", "reviewer", tailnet=[reviewer_login])
            self.proxy_identity = original_login
            session = self.login("Bound", proxy=origin)
            item = f"/api/items/{visible}"
            overview = self.editor("GET", item, session=session, proxy=origin)[0]["values"]["Overview"]
            change = {"changes": {"Overview": {"from": overview, "to": "Reviewed with strict ingress"}},
                      "requester_tailnet_login": replacement_login}

            def queue():
                return self.editor("POST", item + "/update", change, session=session, proxy=origin, status=202)[0]["requestId"]

            changed_binding, legacy_binding = queue(), queue()
            with sqlite3.connect(state / "editor.sqlite3") as conn:
                payload = conn.execute("SELECT payload FROM change_requests WHERE id=?", (changed_binding,)).fetchone()[0]
                assert json.loads(payload)["requester_tailnet_login"] == original_login
                conn.execute("UPDATE change_requests SET payload=json_remove(payload, '$.requester_tailnet_login') WHERE id=?",
                             (legacy_binding,))
            self.grant("Bound", "editor", review=True, tailnet=[replacement_login])
            self.proxy_identity = replacement_login
            session = self.login("Bound", proxy=origin)
            current_binding = queue()
            self.grant("Bound", "editor", review=True, tailnet=[replacement_login.upper(), "unused@example.invalid"])

            self.proxy_identity = reviewer_login
            reviewer = self.login("Reviewer", proxy=origin)
            pending = self.editor("GET", "/api/requests", session=reviewer, proxy=origin)[0]["requests"]
            assert all(original_login not in json.dumps(row) and replacement_login not in json.dumps(row) for row in pending)
            by_id = {row["id"]: row for row in pending}
            assert by_id[changed_binding]["needsResubmission"] and by_id[legacy_binding]["needsResubmission"]
            assert not by_id[current_binding]["needsResubmission"]
            for request in (changed_binding, legacy_binding):
                self.editor("POST", f"/api/requests/{request}/approve", {}, session=reviewer, proxy=origin, status=409)
                self.editor("POST", f"/api/requests/{request}/reject", {}, session=reviewer, proxy=origin)
            assert self.editor("GET", item, session=reviewer, proxy=origin)[0]["values"]["Overview"] == overview
            self.editor("POST", f"/api/requests/{current_binding}/approve", {}, session=reviewer, proxy=origin)
            audit = self.editor("GET", "/admin/audit", **self.admin)[0]["history"]
            assert original_login not in json.dumps(audit) and replacement_login not in json.dumps(audit)

            self.grant("Reviewer", "reviewer")
            self.settings(requireTailnetIdentity=False, publicOrigin="")
        self.editor("GET", "/api/libraries", session=session, status=401)
        keyfile.unlink()
        print("PASS HTTPS-only login, strict gateway proof and session binding, private requester binding rechecked for review", flush=True)

    @contextlib.contextmanager
    def proxy(self, proof):
        fixture = self
        self.proxy_identity = None

        class Gateway(SimpleHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def forward(self):
                safe = ("Authorization", "Content-Type", "Cookie", "Origin", "X-Requested-With", "X-CSRF-Token")
                headers = {key: self.headers[key] for key in safe if key in self.headers}
                headers.update({"Host": self.headers["Host"], "X-Forwarded-Host": self.headers["Host"],
                                "X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.3"})
                if fixture.proxy_identity:
                    headers.update({"X-JME-Tailnet-Proxy": proof, "Tailscale-User-Login": fixture.proxy_identity})
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                conn = HTTPConnection("127.0.0.1", fixture.port, source_address=("127.0.0.2", 0), timeout=30)
                with contextlib.closing(conn):
                    conn.request(self.command, self.path, body or None, headers)
                    response = conn.getresponse()
                    data = response.read()
                    self.send_response(response.status)
                    for header, value in response.getheaders():
                        if header.lower() not in ("date", "server", "content-length", "transfer-encoding", "connection"):
                            self.send_header(header, value)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            do_GET = forward
            do_POST = forward

        with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
            server.socket = self.proxy_tls.wrap_socket(server.socket, server_side=True)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield f"https://127.0.0.1:{server.server_address[1]}"
            finally:
                server.shutdown()
                worker.join(timeout=5)

    def check_interruption(self, series, season, reviewer):
        from concurrent.futures import ThreadPoolExecutor
        gate = self.root / "gate"
        gate.mkdir()
        self.settings(bulkCooldownSeconds=0)
        with ThreadPoolExecutor() as pool:
            (gate / "enable-episode").touch()
            title = self.editor("GET", f"/api/items/{season}", session=reviewer)[0]["item"]["name"]
            effect = pool.submit(self.editor, "POST", f"/api/items/{season}/refresh",
                                 {"full": True, "replaceImages": False, "confirm": title}, session=reviewer, status=409)
            self.until(lambda: assert_file(gate / "episode-1"), retries=30)
            self.grant("Reviewer", "reviewer", revoke=True)
            result = effect.result(timeout=25)[0]
            assert result["status"] == "partial" and result["error"] == "interrupted"
            assert not (gate / "episode-2").exists()
            self.editor("GET", "/api/items", session=reviewer, status=401)
            self.grant("Reviewer", "reviewer")
            reviewer = self.login("Reviewer")
            (gate / "enable-episode").unlink()
            # Keep the native save blocked until after disable returns.
            (gate / "enable-saver").touch()
            try:
                effect = pool.submit(self.editor, "POST", f"/api/items/{series}/update",
                                     {"changes": {"Name": {"to": "Fixture changed series"}}}, session=reviewer, status=409)
                self.until(lambda: assert_file(gate / "saving-series"), retries=30)
                self.settings(enabled=False)
                self.editor("GET", "/api/items", session=reviewer, status=401)
            finally:
                (gate / "release-saver").touch()
            result = effect.result(timeout=25)[0]
            assert result["status"] == "partial" and not (gate / "saving-episode").exists()
        self.settings(enabled=True)
        reviewer = self.login("Reviewer")
        completed, _ = self.editor("POST", f"/api/items/{season}/refresh",
                                    {"full": False, "replaceImages": False, "confirm": title}, session=reviewer)
        history, _ = self.editor("GET", "/admin/audit?category=change", **self.admin)
        records = {event["id"]: event for event in history["history"]}
        record = records[completed["auditId"]]
        assert record["detail"]["completedItems"] == 3 and completed["status"] == "applied"
        assert any(event["outcome"] == "partial" and event["detail"]["startedItems"] > event["detail"]["completedItems"]
                   for event in records.values())
        print("PASS independent revoke during provider dispatch and disable during recursive metadata save, partial audit and no later dispatch", flush=True)
        return reviewer

    def fixture_provider(self):
        if not self.args.provider:
            return
        folder = self.data / "plugins" / "FixtureProvider_1.0.0.0"
        folder.mkdir(parents=True)
        import shutil
        shutil.copyfile(self.args.provider, folder / self.args.provider.name)
        (folder / "meta.json").write_text(json.dumps({
            "guid": "18898bac-2abd-47f0-b729-7fe76860883b", "name": "FixtureProvider",
            "version": "1.0.0.0", "targetAbi": "12.2.0.0", "status": "Active", "autoUpdate": False,
        }))

    def install_catalog(self, repository):
        self.call("POST", "/Repositories", [{"Name": "Local fixture", "Url": repository, "Enabled": True}], status=204, **self.admin)
        encoded = urlencode({"assemblyGuid": GUID, "version": VERSION, "repositoryUrl": repository})
        self.call("POST", "/Packages/Installed/Metadata%20Editor?" + encoded, status=204, **self.admin)
        self.restart()
        packages, _ = self.call("GET", "/Plugins", **self.admin)
        assert any(uuid.UUID(setting(package, "Id", "id")) == uuid.UUID(GUID) for package in packages)
        self.editor("GET", "/healthz")
        print("PASS HTTPS private repository manifest, catalog package checksum/installation and restart", flush=True)

    def manual(self, archive=None):
        with zipfile.ZipFile(archive or self.args.archive) as zip_file:
            assert set(zip_file.namelist()) == {"Jellyfin.Plugin.MetadataEditor.dll", "meta.json"}
            version = json.loads(zip_file.read("meta.json"))["version"]
            folder = self.data / "plugins" / ("Metadata Editor_" + version)
            folder.mkdir(parents=True)
            zip_file.extractall(folder)
        return folder, version

    def upgrade(self):
        from rollback import backup, restore
        self.stop()
        data = self.data
        snapshot = self.root / "plugin-backup"
        backup(data, snapshot, VERSION)
        expected_config = self.root / "config-expected"
        config = data / "plugins" / "configurations" / "Jellyfin.Plugin.MetadataEditor.xml"
        expected_config.write_bytes(config.read_bytes())
        _, version = self.manual(self.args.upgrade_archive)
        assert version != VERSION
        self.start()
        state, _ = self.editor("GET", "/admin/state", **self.admin)
        assert state["plugin"] == version and state["grants"]
        self.settings(bulkMaxEpisodes=9)
        self.stop()
        restore(data, snapshot, False)
        restore(data, snapshot, True)
        assert config.read_bytes() == expected_config.read_bytes()
        self.start()
        rolled_back, _ = self.editor("GET", "/admin/state", **self.admin)
        assert rolled_back["plugin"] == VERSION and rolled_back["settings"] == state["settings"]
        before, _ = self.editor("GET", "/admin/verify", **self.admin)
        assert before["valid"] and before["count"] > 12
        print("PASS versioned upgrade and executable verified offline rollback", flush=True)

    def migrate(self):
        from migration_data import seed
        from import_standalone import Store, verified_import
        from shutil import move
        visible = self.items["Fixture Visible"]
        source = self.root / "legacy"
        exported = self.root / "legacy-inventory.json"
        users = {"editor": self.users["Editor"], "reviewer": self.users["Reviewer"], "withheld": self.users["Bound"]}
        libraries = {"visible": self.libraries["Movies A"]}
        seed(source, exported, users, libraries, visible)
        self.stop()
        root = self.state_path.parent
        backup = self.root / "original-plugin-state"
        move(root, backup)
        report = verified_import(source, root, exported, apply=True)
        assert set(report["disabledGrantIds"]) == set(users.values())
        assert report["unavailableGrantIds"] == [self.users["Bound"]]
        self.start()
        check, _ = self.editor("GET", "/admin/verify", **self.admin)
        assert check == {"valid": True, "count": 1}
        overview, _ = self.editor("GET", "/admin/state", **self.admin)
        assert any(grant["note"] == "München – 漢字 ✨" for grant in overview["grants"])
        assert any(grant["withheld"] and grant["userId"] == self.users["Bound"] for grant in overview["grants"])
        assert all(grant["withheld"] for grant in overview["grants"])
        self.login("Bound", status=401)
        self.login("Reviewer", status=401)
        self.grant("Reviewer", "reviewer", status=428)
        self.grant("Reviewer", "reviewer", confirm=True)
        self.grant("Editor", "editor", review=True, libraries=[self.libraries["Movies A"]], confirm=True)
        reviewer = self.login("Reviewer")
        pending, _ = self.editor("GET", "/api/requests", session=reviewer)
        assert pending["requests"][0]["needsResubmission"]
        self.editor("POST", "/api/requests/1/approve", {}, session=reviewer, status=409)
        self.editor("POST", "/api/requests/1/reject", {}, session=reviewer)
        assert self.editor("GET", f"/api/items/{visible}", session=reviewer)[0]["values"]["Name"] == "Fixture Visible"
        self.stop()
        # Simulate an interrupted persisted intent only in this fixture DB.
        with sqlite3.connect(self.state_path) as conn:
            conn.execute("""INSERT INTO editor_intents(ts,item_id,operation,actor_id,actor_name,status,command)
                            VALUES(?,?,?,?,?,?,?)""",
                         ("2026-11-29T00:00:00+00:00", visible, "update", self.users["Editor"], "Editor", "running", "{}"))
        self.start()
        check, _ = self.editor("GET", "/admin/verify", **self.admin)
        assert check["valid"] and check["count"] > 2
        with sqlite3.connect(self.state_path) as conn:
            assert conn.execute("SELECT status FROM editor_intents ORDER BY id DESC LIMIT 1").fetchone()[0] == "interrupted"
        self.stop()
        migrated = Store(str(root))
        try:
            assert migrated.verify_chain()[0]
        finally:
            migrated.close()
        move(root, self.root / "migrated-state")

        # Recreate the previous release's v1 DB markers from the synthetic import.
        verified_import(source, root, exported, apply=True)
        with sqlite3.connect(self.state_path) as conn:
            conn.executescript("""
                PRAGMA user_version=1;
                DELETE FROM meta WHERE key='editor_legacy_request_max';
                CREATE TABLE editor_intents(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, item_id TEXT NOT NULL,
                    operation TEXT NOT NULL, actor_id TEXT NOT NULL, actor_name TEXT NOT NULL,
                    request INTEGER, status TEXT NOT NULL, command TEXT NOT NULL);
                CREATE UNIQUE INDEX editor_claim ON editor_intents(request) WHERE request IS NOT NULL AND status='running';
                """)
            conn.execute("DELETE FROM editor_disabled_grants WHERE user_id != ?", (users["withheld"],))
        self.start()
        overview, _ = self.editor("GET", "/admin/state", **self.admin)
        assert len(overview["grants"]) == 3 and all(grant["withheld"] for grant in overview["grants"])
        self.login("Reviewer", status=401)
        self.stop()
        move(root, self.root / "version-1-import-upgraded")
        move(backup, root)
        print("PASS offline import and v1 import upgrade, all grants withheld, explicit policy confirmation, "
              "legacy request resubmission, interrupted intent recovery and Python/C# chain compatibility", flush=True)

    def lifecycle(self):
        self.call("POST", f"/Plugins/{GUID}/{VERSION}/Disable", status=204, **self.admin)
        self.restart()
        self.editor("GET", "/healthz", status=404)
        assert self.state_path.is_file()
        self.call("POST", f"/Plugins/{GUID}/{VERSION}/Enable", status=204, **self.admin)
        self.restart()
        self.editor("GET", "/healthz")
        self.call("DELETE", f"/Plugins/{GUID}/{VERSION}", status=204, **self.admin)
        self.restart()
        self.editor("GET", "/healthz", status=404)
        assert self.state_path.is_file()
        self.stop()
        self.manual()
        self.start()
        verified, _ = self.editor("GET", "/admin/verify", **self.admin)
        assert verified["valid"] and verified["count"] > 12
        print("PASS disable/enable, uninstall, restart and reinstall with retained state", flush=True)


def assert_file(path):
    assert path.is_file(), "Expected fixture gate signal"


def png():
    def chunk(kind, bytes_):
        return struct.pack(">I", len(bytes_)) + kind + bytes_ + struct.pack(">I", zlib.crc32(kind + bytes_))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"Comment\x00Synthetic image metadata")
            + chunk(b"IDAT", zlib.compress((b"\0" + b"\xb4\x40\x20" * 64) * 64)) + chunk(b"IEND", b""))


class QuietCatalog(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


class CatalogServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        import sys
        if not isinstance(sys.exception(), (ConnectionResetError, BrokenPipeError)):
            super().handle_error(request, client_address)


@contextlib.contextmanager
def catalog(fixture):
    root = fixture.root / "repository"
    root.mkdir()
    certificate = root.with_suffix(".crt")
    key = root.with_suffix(".key")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-keyout", str(key), "-out", str(certificate), "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    server = CatalogServer(("127.0.0.1", 0), partial(QuietCatalog, directory=root))
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        base = f"https://127.0.0.1:{server.server_address[1]}"
        subprocess.run(["python3", str(ROOT / "plugin/package.py"), "--output", str(root), "--base-url", base],
                       stdout=subprocess.DEVNULL, check=True)
        assert (root / fixture.args.archive.name).read_bytes() == fixture.args.archive.read_bytes(), "catalog archive differs from input"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        fixture.cert = certificate
        try:
            yield base + "/manifest.json"
        finally:
            server.shutdown()
            thread.join(timeout=5)
    finally:
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--jellyfin", default="/usr/bin/jellyfin")
    parser.add_argument("--ffmpeg", default="/usr/lib/jellyfin-ffmpeg/ffmpeg")
    parser.add_argument("--web", default="/usr/share/jellyfin/web")
    parser.add_argument("--official-image", action="store_true", help="use official image paths and disposable /config and /cache mounts")
    parser.add_argument("--base", default="/fixture", choices=("", "/fixture"))
    parser.add_argument("--provider", type=Path, help="optional DLL from tests/plugin/provider")
    parser.add_argument("--chromium", help="optional Chromium executable for the headless editor and admin UI")
    parser.add_argument("--catalog", action="store_true", help="install via a private loopback HTTPS catalog instead of manual extraction")
    parser.add_argument("--upgrade-archive", type=Path, help="optional later build to load and roll back")
    parser.add_argument("--migration", action="store_true", help="exercise a staged standalone migration and recovery")
    parser.add_argument("--keep", action="store_true", help="Keep private disposable fixture files for diagnosis")
    args = parser.parse_args()
    global VERSION
    with zipfile.ZipFile(args.archive) as archive:
        VERSION = json.loads(archive.read("meta.json"))["version"]
    root = Path(tempfile.mkdtemp(prefix="jme-plugin-fixture-"))
    fixture = None
    try:
        fixture = Fixture(root, args)
        fixture.fixture_provider()
        if not args.catalog:
            fixture.manual()
        with (catalog(fixture) if args.catalog else contextlib.nullcontext(None)) as repository:
            fixture.start()
            if args.official_image:
                version = setting(fixture.call("GET", "/System/Info/Public")[0], "Version", "version")
                assert version in ("12.2.0", "12.2.0.0"), version
                print(f"PASS official image server {version} with /config program data and /cache", flush=True)
            fixture.bootstrap()
            if repository:
                fixture.install_catalog(repository)
            fixture.setup()
            fixture.check()
            if args.upgrade_archive:
                fixture.upgrade()
            fixture.lifecycle()
            if args.migration:
                fixture.migrate()
    finally:
        if fixture is not None:
            fixture.stop()
        if args.keep:
            print(f"Disposable fixture retained at {root}", flush=True)
        else:
            import shutil
            shutil.rmtree(root)


if __name__ == "__main__":
    main()
