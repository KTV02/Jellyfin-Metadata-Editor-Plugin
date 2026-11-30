"""A small in-process Jellyfin double that enforces per-user library access.

It implements only the endpoints the editor uses, mimics Jellyfin's
UpdateItem semantics for the relevant fields, and records every request so
tests can assert exactly which privileged calls were made.
"""
from __future__ import annotations

import base64
import copy
import json
import re
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_KEY = "5" * 32  # synthetic test value  gitleaks:allow
LIB_MOVIES = "1" * 32
LIB_SHOWS = "2" * 32
LIB_SECRET = "3" * 32
MOVIE = "a" * 32
SECRET_MOVIE = "b" * 32
SERIES = "c" * 32
SEASON = "d" * 32
EPISODE = "e" * 32
EP2 = "f" * 31 + "0"
U_EDITOR = "1" * 31 + "a"
U_VIEWER = "1" * 31 + "b"
U_OUTSIDER = "1" * 31 + "c"
U_REVIEWER = "1" * 31 + "d"
U_ADMIN = "1" * 31 + "e"


def _movie(item_id, name, lib):
    return {"Id": item_id, "Name": name, "Type": "Movie", "ParentId": lib, "_lib": lib,
            "OriginalTitle": name, "Overview": "Original overview", "ProductionYear": 2001,
            "PremiereDate": "2001-05-04T00:00:00.0000000Z", "CommunityRating": 6.5,
            "Genres": ["Drama"], "Tags": ["family"], "ProviderIds": {"Imdb": "tt0000001", "Tmdb": "11", "Custom": "keep"},
            "LockData": False, "LockedFields": [], "People": [{"Name": "Actor A", "Type": "Actor"}],
            "Studios": [{"Name": "Studio"}], "OfficialRating": "PG-13", "Path": "/fixture/media/movies/x.mkv",
            "Taglines": ["Tag"], "DateCreated": "2020-01-01T00:00:00.0000000Z",
            "ImageTags": {"Primary": "t1"}, "ExternalUrls": [{"Name": "IMDb", "Url": "https://www.imdb.com/title/tt0000001"},
                                                             {"Name": "Evil", "Url": "javascript:alert(1)"}]}


def default_state():
    items = {
        LIB_MOVIES: {"Id": LIB_MOVIES, "Name": "Movies", "Type": "CollectionFolder", "CollectionType": "movies", "_lib": LIB_MOVIES},
        LIB_SHOWS: {"Id": LIB_SHOWS, "Name": "Series", "Type": "CollectionFolder", "CollectionType": "tvshows", "_lib": LIB_SHOWS},
        LIB_SECRET: {"Id": LIB_SECRET, "Name": "Private", "Type": "CollectionFolder", "CollectionType": "movies", "_lib": LIB_SECRET},
        MOVIE: _movie(MOVIE, "Test Movie", LIB_MOVIES),
        SECRET_MOVIE: _movie(SECRET_MOVIE, "Secret Movie", LIB_SECRET),
        SERIES: {**_movie(SERIES, "Test Show", LIB_SHOWS), "Type": "Series", "ProviderIds": {"Tvdb": "555"}},
        SEASON: {**_movie(SEASON, "Season 1", LIB_SHOWS), "Type": "Season", "IndexNumber": 1, "SeriesId": SERIES,
                 "SeriesName": "Test Show", "ParentId": SERIES, "ProviderIds": {}},
        EPISODE: {**_movie(EPISODE, "Pilot", LIB_SHOWS), "Type": "Episode", "IndexNumber": 2, "ParentIndexNumber": 1,
                  "SeriesId": SERIES, "SeasonId": SEASON, "SeriesName": "Test Show", "ParentId": SEASON,
                  "ProviderIds": {"Tvdb": "777"}},
        EP2: {**_movie(EP2, "Second", LIB_SHOWS), "Type": "Episode", "IndexNumber": 2, "ParentIndexNumber": 1,
              "SeriesId": SERIES, "SeasonId": SEASON, "SeriesName": "Test Show", "ParentId": SEASON, "ProviderIds": {}},
    }
    def user(uid, name, libs, admin=False, blocked=()):
        return {"Id": uid, "Name": name, "_pw": name + "-pw", "_libs": set(libs),
                "Policy": {"IsAdministrator": admin, "IsDisabled": False, "InvalidLoginAttemptCount": 0,
                           "LoginAttemptsBeforeLockout": -1, "BlockedTags": list(blocked), "AllowedTags": []}}
    users = {
        U_EDITOR: user(U_EDITOR, "editor", [LIB_MOVIES, LIB_SHOWS]),
        U_VIEWER: user(U_VIEWER, "viewer", [LIB_MOVIES]),
        U_OUTSIDER: user(U_OUTSIDER, "outsider", [LIB_MOVIES]),
        U_REVIEWER: user(U_REVIEWER, "reviewer", [LIB_MOVIES, LIB_SHOWS], blocked=["adult"]),
        U_ADMIN: user(U_ADMIN, "admin", [LIB_MOVIES, LIB_SHOWS, LIB_SECRET], admin=True),
    }
    return {"items": items, "users": users, "tokens": {}, "requests": [], "images": {MOVIE: {"Primary": [_png_bytes()]}},
            "transcoding": False, "fail_update": False}


def _png_bytes():
    import struct, zlib
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\x80\x80\x80" * 100 for _ in range(150))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 100, 150, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class FakeJellyfin:
    def __init__(self):
        self.state = default_state()
        self.lock = threading.Lock()
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                status, payload, ctype = fake.handle(method, self.path, self.headers, body)
                data = payload if isinstance(payload, bytes) else (json.dumps(payload).encode() if payload is not None else b"")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_DELETE(self):
                self._handle("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    # ---------------------------------------------------------------
    def calls(self, method=None, prefix=""):
        return [r for r in self.state["requests"] if (method is None or r[0] == method) and r[1].startswith(prefix)]

    def _who(self, headers):
        auth = headers.get("Authorization") or ""
        m = re.search(r'Token="([^"]+)"', auth)
        if not m:
            return None, None
        tok = m.group(1)
        if tok == API_KEY:
            return "admin", None
        uid = self.state["tokens"].get(tok)
        return ("user", uid) if uid else ("invalid", None)

    def _visible(self, uid, item):
        user = self.state["users"][uid]
        return item.get("_lib") in user["_libs"]

    @staticmethod
    def _public(item):
        return {k: copy.deepcopy(v) for k, v in item.items() if not k.startswith("_")}

    def handle(self, method, path, headers, body):
        with self.lock:
            parts = urllib.parse.urlsplit(path)
            q = {k: v[-1] for k, v in urllib.parse.parse_qs(parts.query).items()}
            kind, uid = self._who(headers)
            self.state["requests"].append((method, parts.path, kind, q, body))
            try:
                return self._route(method, parts.path, q, kind, uid, body, headers)
            except KeyError:
                return 404, None, "application/json"

    def _route(self, method, p, q, kind, uid, body, headers):
        S = self.state
        J = "application/json"
        if p == "/System/Info/Public":
            return 200, {"Version": "12.2.0"}, J
        if p == "/Users/AuthenticateByName" and method == "POST":
            data = json.loads(body)
            for u in S["users"].values():
                if u["Name"].lower() == data["Username"].lower():
                    if u["Policy"]["IsDisabled"]:
                        return 401, None, J
                    if data["Pw"] != u["_pw"]:
                        u["Policy"]["InvalidLoginAttemptCount"] += 1
                        return 401, None, J
                    u["Policy"]["InvalidLoginAttemptCount"] = 0
                    tok = secrets.token_hex(16)
                    S["tokens"][tok] = u["Id"]
                    return 200, {"AccessToken": tok, "User": {"Id": u["Id"], "Name": u["Name"], "Policy": u["Policy"]}}, J
            return 401, None, J
        if kind in (None, "invalid"):
            return 401, None, J
        if p == "/Sessions/Logout":
            tok = re.search(r'Token="([^"]+)"', headers.get("Authorization")).group(1)
            S["tokens"].pop(tok, None)
            return 204, None, J
        if p == "/Users/Me":
            u = S["users"][uid]
            return 200, {"Id": u["Id"], "Name": u["Name"], "Policy": u["Policy"]}, J
        m = re.fullmatch(r"/Users/(\w+)", p)
        if m and kind == "admin":
            u = S["users"][m.group(1)]
            return 200, {"Id": u["Id"], "Name": u["Name"], "Policy": copy.deepcopy(u["Policy"])}, J
        if p == "/Users" and kind == "admin":
            return 200, [{"Id": u["Id"], "Name": u["Name"], "Policy": u["Policy"]} for u in S["users"].values()], J
        if p == "/Library/VirtualFolders" and kind == "admin":
            return 200, [{"Name": S["items"][i]["Name"], "ItemId": i, "CollectionType": S["items"][i]["CollectionType"]}
                         for i in (LIB_MOVIES, LIB_SHOWS, LIB_SECRET)], J
        if p == "/Sessions" and kind == "admin":
            return 200, ([{"NowPlayingItem": {"Id": MOVIE}, "TranscodingInfo": {"IsVideoDirect": False}}]
                         if S["transcoding"] else []), J
        if p == "/UserViews":
            assert q["userId"] == uid
            return 200, {"Items": [self._public(S["items"][l]) for l in sorted(S["users"][uid]["_libs"])]}, J
        if p == "/Items" and method == "GET":
            assert kind == "user" and q["userId"] == uid
            types = q.get("includeItemTypes", "").split(",")
            out = [self._public(i) for i in S["items"].values() if i["Type"] in types and self._visible(uid, i)]
            if "parentId" in q:
                out = [i for i in out if i.get("ParentId") == q["parentId"] or S["items"][i["Id"]]["_lib"] == q["parentId"] and q["parentId"] in (LIB_MOVIES, LIB_SHOWS, LIB_SECRET) or (q["parentId"] == SERIES and i.get("SeriesId") == SERIES)]
            if "searchTerm" in q:
                out = [i for i in out if q["searchTerm"].lower() in i["Name"].lower()]
            start, limit = int(q.get("startIndex", 0)), int(q.get("limit", 50))
            return 200, {"Items": out[start:start + limit], "TotalRecordCount": len(out)}, J
        m = re.fullmatch(r"/Items/(\w{32})", p)
        if m:
            item = S["items"].get(m.group(1))
            if item is None:
                return 404, None, J
            if method == "GET":
                # Jellyfin 12.2: userId is required, and its visibility applies
                # even when the service key is used.
                if "userId" not in q:
                    return 400, None, J
                if kind == "user" and q["userId"] != uid:
                    return 403, None, J
                if not self._visible(q["userId"], item):
                    return 404, None, J
                return 200, self._public(item), J
            if method == "POST":
                if kind != "admin":
                    return 403, None, J
                if S["fail_update"]:
                    return 500, None, J
                self._update(item, json.loads(body))
                return 204, None, J
        m = re.fullmatch(r"/Items/(\w{32})/Ancestors", p)
        if m:
            item = S["items"][m.group(1)]
            if kind == "user" and not self._visible(uid, item):
                return 404, None, J
            return 200, [{"Id": item["_lib"], "Type": "CollectionFolder"}], J
        m = re.fullmatch(r"/Items/(\w{32})/MetadataEditor", p)
        if m and kind == "admin":
            t = S["items"][m.group(1)]["Type"]
            keys = {"Movie": ["Imdb", "Tmdb"], "Series": ["Imdb", "Tmdb", "Tvdb"], "Season": ["Tvdb"],
                    "Episode": ["Imdb", "Tvdb"]}[t]
            return 200, {"ExternalIdInfos": [{"Key": k, "Name": k} for k in keys]}, J
        m = re.fullmatch(r"/Items/(\w{32})/Refresh", p)
        if m:
            return (204, None, J) if kind == "admin" else (403, None, J)
        m = re.fullmatch(r"/Items/RemoteSearch/(Movie|Series)", p)
        if m:
            info = (json.loads(body) if body else {}).get("SearchInfo") or {}
            imdb = (info.get("ProviderIds") or {}).get("Imdb")
            if imdb and not info.get("Name"):
                # Mirrors Jellyfin 12.2: TheMovieDb's find-by-IMDb result omits the
                # IMDb ID, OMDb includes it. The third result is a decoy.
                if imdb == "tt0000404":
                    return 200, [], J
                return 200, [{"Name": "Right Movie", "ProductionYear": 1999, "ProviderIds": {"Tmdb": "603"},
                              "ImageUrl": "https://image.tmdb.org/t/p/original/x.jpg", "SearchProviderName": "TheMovieDb"},
                             {"Name": "Right Movie", "ProductionYear": 1999, "ProviderIds": {"Imdb": imdb},
                              "SearchProviderName": "The Open Movie Database"},
                             {"Name": "Decoy", "ProviderIds": {"Imdb": "tt0000001", "Tmdb": "2"}}], J
            return 200, [{"Name": "Right Movie", "ProductionYear": 1999, "ProviderIds": {"Tmdb": "603", "Imdb": "tt0133093"},
                          "ImageUrl": "https://image.tmdb.org/t/p/original/x.jpg", "SearchProviderName": "TheMovieDb"},
                         {"Name": "Evil", "ProviderIds": {"Tmdb": "1"}, "ImageUrl": "http://169.254.169.254/latest"}], J
        m = re.fullmatch(r"/Items/RemoteSearch/Apply/(\w{32})", p)
        if m:
            if kind != "admin":
                return 403, None, J
            data = json.loads(body)
            item = S["items"][m.group(1)]
            item["ProviderIds"] = data["ProviderIds"]
            item["Name"] = data["Name"]
            return 204, None, J
        m = re.fullmatch(r"/Items/(\w{32})/RemoteImages", p)
        if m:
            return 200, {"Images": [{"Url": "https://image.tmdb.org/t/p/original/p1.jpg", "ThumbnailUrl": "https://image.tmdb.org/t/p/w300/p1.jpg",
                                     "ProviderName": "TheMovieDb", "Width": 1000, "Height": 1500},
                                    {"Url": "https://evil.example/p2.jpg", "ProviderName": "Evil"}], "TotalRecordCount": 2}, J
        m = re.fullmatch(r"/Items/(\w{32})/RemoteImages/Download", p)
        if m:
            if kind != "admin":
                return 403, None, J
            S["images"].setdefault(m.group(1), {})[q["type"]] = [_png_bytes()]
            return 204, None, J
        m = re.fullmatch(r"/Items/(\w{32})/Images", p)
        if m:
            imgs = S["images"].get(m.group(1), {})
            return 200, [{"ImageType": t, "ImageIndex": i, "Width": 100, "Height": 150, "Size": len(b)}
                         for t, lst in imgs.items() for i, b in enumerate(lst)], J
        m = re.fullmatch(r"/Items/(\w{32})/Images/(\w+)(?:/(\d+))?", p)
        if m:
            item_id, typ, idx = m.group(1), m.group(2), int(m.group(3) or 0)
            imgs = S["images"].setdefault(item_id, {})
            if method == "GET":
                lst = imgs.get(typ) or []
                if idx >= len(lst):
                    return 404, None, J
                return 200, lst[idx], "image/png"
            if kind != "admin":
                return 403, None, J
            if method == "POST":
                data = base64.b64decode(body)
                if typ == "Backdrop" and m.group(3) is None:
                    imgs.setdefault(typ, []).append(data)
                else:
                    lst = imgs.setdefault(typ, [])
                    if idx < len(lst):
                        lst[idx] = data
                    else:
                        lst.append(data)
                return 204, None, J
            if method == "DELETE":
                lst = imgs.get(typ) or []
                if idx < len(lst):
                    lst.pop(idx)
                return 204, None, J
        m = re.fullmatch(r"/Shows/(\w{32})/(Seasons|Episodes)", p)
        if m:
            want = "Season" if m.group(2) == "Seasons" else "Episode"
            return 200, {"Items": [self._public(i) for i in S["items"].values() if i["Type"] == want and self._visible(uid, i)]}, J
        return 404, None, J

    def _update(self, item, dto):
        # Mirrors the relevant parts of Jellyfin's ItemUpdateController.UpdateItem.
        for key in ("Name", "ForcedSortName", "OriginalTitle", "CommunityRating", "IndexNumber", "ParentIndexNumber",
                    "IndexNumberEnd", "Overview", "Genres", "Tags", "EndDate", "PremiereDate", "ProductionYear",
                    "OfficialRating", "LockData", "ProviderIds"):
            item[key] = dto.get(key)
        for key in ("People", "Studios", "Taglines", "LockedFields"):
            if dto.get(key) is not None:
                item[key] = dto[key]
        item["ProviderIds"] = {k: v for k, v in (dto.get("ProviderIds") or {}).items() if v}
