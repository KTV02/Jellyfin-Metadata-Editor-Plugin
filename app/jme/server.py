"""HTTP layer: routing, request hardening, sessions, CSRF and security headers."""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import socketserver
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from . import __version__
from .jellyfin import JellyfinError
from .ratelimit import SlidingWindow
from .service import AppError, AuthError, Service
from .sessions import COOKIE

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
STATIC_FILES = {"/": ("index.html", "text/html; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                "/app.css": ("app.css", "text/css; charset=utf-8"),
                "/icon.svg": ("icon.svg", "image/svg+xml")}
PROBE_ASSETS = {"/icon.svg"}
ID = r"([0-9a-f]{32})"
IDENTITY_RE = re.compile(r"[A-Za-z0-9._%+@:\-]{1,254}")
IP_RE = re.compile(r"[0-9A-Fa-f:.]{2,45}")
JSON_LIMIT = 64 * 1024


def log(event, **fields):
    record = {"ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), "event": event}
    record.update({k: v for k, v in fields.items() if v is not None})
    sys.stdout.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


class Route:
    def __init__(self, method, pattern, handler, *, auth=True, role="viewer", csrf=None, body="json",
                 max_body=JSON_LIMIT):
        self.method, self.regex, self.handler = method, re.compile(pattern + r"\Z"), handler
        self.auth, self.role, self.body, self.max_body = auth, role, body, max_body
        self.csrf = (method == "POST") if csrf is None else csrf


class App:
    def __init__(self, cfg, service: Service):
        self.cfg, self.svc = cfg, service
        self.static = {}
        for path, (name, ctype) in STATIC_FILES.items():
            data = (STATIC_DIR / name).read_bytes()
            self.static[path] = (data, ctype, '"' + hashlib.sha256(data).hexdigest()[:32] + '"')
        self.req_budget = SlidingWindow(600, 60)
        self.anon_budget = SlidingWindow(120, 60)
        hosts = " ".join("https://" + h for h in cfg.remote_image_hosts)
        self.csp = ("default-src 'none'; script-src 'self'; style-src 'self'; "
                    f"img-src 'self' blob: {hosts}; connect-src 'self'; form-action 'none'; "
                    "frame-ancestors 'none'; base-uri 'none'")
        r = Route
        self.routes = [
            r("GET", r"/healthz", self.h_health, auth=False),
            r("GET", r"/api/session", self.h_session, auth=False),
            r("POST", r"/api/login", self.h_login, auth=False, max_body=4096),
            r("POST", r"/api/logout", self.h_logout),
            r("GET", r"/api/libraries", self.h_libraries),
            r("GET", r"/api/items", self.h_items),
            r("GET", rf"/api/items/{ID}", self.h_item),
            r("GET", rf"/api/items/{ID}/children", self.h_children),
            r("GET", rf"/api/items/{ID}/image/(\w+)", self.h_image),
            r("GET", rf"/api/items/{ID}/history", self.h_item_history),
            r("POST", rf"/api/items/{ID}/preview", self.h_preview, role="editor"),
            r("POST", rf"/api/items/{ID}/update", self.h_update, role="editor"),
            r("POST", rf"/api/items/{ID}/refresh", self.h_refresh, role="editor"),
            r("POST", rf"/api/items/{ID}/identify/search", self.h_identify_search, role="editor"),
            r("POST", rf"/api/items/{ID}/identify/apply", self.h_identify_apply, role="editor"),
            r("POST", rf"/api/items/{ID}/identify/imdb", self.h_identify_imdb, role="editor"),
            r("GET", rf"/api/items/{ID}/remote-images", self.h_remote_images, role="editor"),
            r("POST", rf"/api/items/{ID}/remote-images/apply", self.h_remote_apply, role="editor"),
            r("POST", rf"/api/items/{ID}/images/(\w+)", self.h_upload, role="editor", body="image",
              max_body=cfg.upload_max_bytes),
            r("POST", rf"/api/items/{ID}/images/(\w+)/delete", self.h_image_delete, role="editor"),
            r("GET", r"/api/history", self.h_history),
            r("POST", r"/api/history/(\d{1,12})/revert", self.h_revert, role="editor"),
            r("GET", r"/api/requests", self.h_requests),
            r("POST", r"/api/requests/(\d{1,12})/(approve|reject)", self.h_decide),
        ]

    # ------------------------------------------------------------ handlers
    def h_health(self, ctx):
        ok = True
        try:
            self.svc.store._q("SELECT 1")
        except Exception:
            ok = False
        body = {"status": "ok" if ok else "degraded", "version": __version__,
                "sessions": self.svc.sessions.count()}
        if ctx.query.get("deep") == "1":
            try:
                body["jellyfin"] = bool(self.svc.jf.public_info())
            except JellyfinError:
                body["jellyfin"] = False
                ok = False
        return (200 if ok else 503), body

    def h_session(self, ctx):
        s = ctx.session
        if s is None:
            return 200, {"authenticated": False, "identity": ctx.identity_name}
        try:
            p = self.svc.principal(s, ctx.identity, ctx.request_id)
        except AuthError:
            ctx.clear_cookie = True
            return 200, {"authenticated": False, "identity": ctx.identity_name}
        return 200, {"authenticated": True, "user": p.username, "role": p.role, "csrf": s.csrf,
                     "reviewRequired": p.grant["review_required"],
                     "restrictedLibraries": bool(p.grant["library_ids"]),
                     "jellyfin": self.cfg.jellyfin_public_url or None, "version": __version__}

    def h_login(self, ctx):
        if ctx.headers.get("X-Requested-With") != "jme":
            raise AppError(403, "forbidden", "Request rejected.")
        body = ctx.json
        raw, session = self.svc.login(body.get("username"), body.get("password"), ctx.identity,
                                      ctx.client_key, ctx.request_id)
        ctx.set_cookie = raw
        return 200, {"authenticated": True, "user": session.username,
                     "role": self.svc.store.get_grant(session.user_id)["role"], "csrf": session.csrf}

    def h_logout(self, ctx):
        self.svc.logout(ctx.session, ctx.request_id)
        ctx.clear_cookie = True
        return 200, {"authenticated": False}

    def h_libraries(self, ctx):
        return 200, {"libraries": self.svc.libraries(ctx.p)}

    def h_items(self, ctx):
        q = ctx.query
        lib = q.get("library") or None
        if lib and not re.fullmatch(r"[0-9a-f]{32}", lib):
            raise AppError(400, "bad_request", "Invalid library.")
        types = [t for t in (q.get("types") or "").split(",") if t] or None
        return 200, self.svc.browse(ctx.p, library_id=lib, search=q.get("search"),
                                    start=_int(q.get("start"), 0), limit=_int(q.get("limit"), 48), types=types)

    def h_item(self, ctx, item_id):
        return 200, self.svc.item_view(ctx.p, item_id)

    def h_children(self, ctx, item_id):
        return 200, self.svc.children(ctx.p, item_id)

    def h_image(self, ctx, item_id, image_type):
        index = ctx.query.get("index")
        index = _int(index, None) if index is not None else None
        data, ctype = self.svc.image(ctx.p, item_id, image_type, index, _int(ctx.query.get("w"), 320))
        return 200, (data, ctype)

    def h_item_history(self, ctx, item_id):
        return 200, self.svc.item_history(ctx.p, item_id)

    def h_preview(self, ctx, item_id):
        return 200, self.svc.update(ctx.p, item_id, ctx.json.get("changes"), preview=True, request_id=ctx.request_id)

    def h_update(self, ctx, item_id):
        res = self.svc.update(ctx.p, item_id, ctx.json.get("changes"), preview=False,
                              reason=ctx.json.get("reason") or "", request_id=ctx.request_id)
        return (202 if res.get("status") == "pending_review" else 200), res

    def h_refresh(self, ctx, item_id):
        b = ctx.json
        res = self.svc.refresh(ctx.p, item_id, full=b.get("full"), replace_images=b.get("replaceImages"),
                               confirm=b.get("confirm"), reason=b.get("reason") or "", request_id=ctx.request_id)
        return (202 if res.get("status") == "pending_review" else 200), res

    def h_identify_search(self, ctx, item_id):
        return 200, self.svc.identify_search(ctx.p, item_id, ctx.json, ctx.request_id)

    def h_identify_imdb(self, ctx, item_id):
        return 200, self.svc.imdb_lookup(ctx.p, item_id, ctx.json.get("imdb"), ctx.request_id)

    def h_identify_apply(self, ctx, item_id):
        b = ctx.json
        res = self.svc.identify_apply(ctx.p, item_id, b.get("candidate"), b.get("replaceImages"),
                                      b.get("reason") or "", ctx.request_id)
        return (202 if res.get("status") == "pending_review" else 200), res

    def h_remote_images(self, ctx, item_id):
        return 200, self.svc.remote_images(ctx.p, item_id, ctx.query.get("type", "Primary"),
                                           _int(ctx.query.get("start"), 0), ctx.request_id)

    def h_remote_apply(self, ctx, item_id):
        res = self.svc.remote_image_apply(ctx.p, item_id, ctx.json.get("candidate"),
                                          ctx.json.get("reason") or "", ctx.request_id)
        return (202 if res.get("status") == "pending_review" else 200), res

    def h_upload(self, ctx, item_id, image_type):
        index = ctx.query.get("index")
        index = _int(index, -1) if index is not None else None
        res = self.svc.upload_image(ctx.p, item_id, image_type, index, ctx.raw, ctx.content_type,
                                    request_id=ctx.request_id)
        return (202 if res.get("status") == "pending_review" else 200), res

    def h_image_delete(self, ctx, item_id, image_type):
        index = ctx.json.get("index")
        res = self.svc.delete_image(ctx.p, item_id, image_type, index, ctx.json.get("reason") or "",
                                    ctx.request_id)
        return (202 if res.get("status") == "pending_review" else 200), res

    def h_history(self, ctx):
        before = ctx.query.get("before")
        return 200, self.svc.recent(ctx.p, _int(before, None) if before else None)

    def h_revert(self, ctx, audit_id):
        res = self.svc.revert(ctx.p, int(audit_id), ctx.json.get("confirm") is True,
                              ctx.json.get("reason") or "", ctx.request_id)
        return (202 if res.get("status") == "pending_review" else 200), res

    def h_requests(self, ctx):
        return 200, self.svc.list_requests(ctx.p, ctx.query.get("status", "pending"))

    def h_decide(self, ctx, rid, decision):
        return 200, self.svc.decide_request(ctx.p, int(rid), decision == "approve", ctx.json.get("note") or "",
                                            ctx.request_id)


def _int(value, default):
    if value is None or value == "":
        return default
    if not re.fullmatch(r"-?\d{1,9}", str(value)):
        raise AppError(400, "bad_request", "Invalid number.")
    return int(value)


class Ctx:
    __slots__ = ("headers", "query", "json", "raw", "content_type", "session", "p", "identity",
                 "identity_name", "client_key", "request_id", "set_cookie", "clear_cookie")

    def __init__(self):
        for k in self.__slots__:
            setattr(self, k, None)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "jme"
    sys_version = ""
    timeout = 30
    app: App = None  # set by make_server

    def address_string(self):
        return "unix" if not isinstance(self.client_address, tuple) else self.client_address[0]

    def log_message(self, fmt, *args):  # replaced by structured logs
        return

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionError, socket.timeout, TimeoutError):
            self.close_connection = True

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_HEAD(self):
        self._reject(405)

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = do_HEAD

    def _reject(self, status, message="Method not allowed"):
        self._body_read = False
        self._send(status, {"error": "rejected", "message": message}, ctx=None)

    def _unread_body(self):
        """True if the client sent a body we did not consume.

        Answering without consuming it would leave the bytes on a keep-alive
        connection, where they would be parsed as the next request (request
        desync behind the shared Tailscale Serve upstream connection).
        """
        if getattr(self, "_body_read", False):
            return False
        length = self.headers.get("Content-Length") if self.headers else None
        return bool(self.headers and (self.headers.get("Transfer-Encoding") or (length and length != "0")))

    # -------------------------------------------------------------- core
    def _dispatch(self, method):
        app = self.app
        ctx = Ctx()
        self._body_read = False
        ctx.request_id = secrets.token_hex(8)
        started = time.monotonic()
        status = 500
        try:
            parts = urllib.parse.urlsplit(self.path)
            path = parts.path
            if len(self.path) > 2048 or "\\" in path or "//" in path:
                raise AppError(400, "bad_request", "Bad request.")
            query = urllib.parse.parse_qs(parts.query, keep_blank_values=False, max_num_fields=20)
            ctx.query = {k: v[-1] for k, v in query.items()}
            ctx.headers = self.headers
            host = (self.headers.get("Host") or "").lower()
            if app.cfg.socket_path and host == "localhost" and self.headers.get("X-Forwarded-Host"):
                # Tailscale Serve proxies to a Unix socket with "Host: localhost"
                # and the requested authority in X-Forwarded-Host. Only Serve
                # (root) and uid 1000 can open the socket.
                host = self.headers.get("X-Forwarded-Host").split(",")[0].strip().lower()
            if path == "/healthz" and host in ("localhost", "127.0.0.1", "health"):
                pass
            elif host != app.cfg.public_host.lower():
                app.svc.security("host_rejected", request_id=ctx.request_id, detail={"host": host[:100]})
                raise AppError(421, "misdirected", "Unknown host.")
            # Identity headers are trusted only in Tailscale mode, where Tailscale
            # Serve sets them and overwrites anything a client sends. Behind any
            # other proxy a client could forge them, so they are ignored.
            ident = self.headers.get("Tailscale-User-Login") if app.cfg.require_tailscale_identity else None
            if ident is not None and not IDENTITY_RE.fullmatch(ident):
                ident = None
            ctx.identity = ident.casefold() if ident else None
            name = (self.headers.get("Tailscale-User-Name") or "") if ctx.identity else ""
            ctx.identity_name = name[:80] if name.isprintable() else None
            ctx.client_key = ctx.identity or self._client_ip_key()
            if path in app.static and method == "GET":
                status = self._static(path)
                return
            route, args = None, ()
            for r in app.routes:
                m = r.regex.match(path)
                if m:
                    if r.method != method:
                        continue
                    route, args = r, m.groups()
                    break
            if route is None:
                raise AppError(404, "not_found", "Not found.")
            if path != "/healthz" and app.cfg.require_tailscale_identity and not ctx.identity:
                app.svc.security("identity_missing", request_id=ctx.request_id)
                raise AppError(403, "identity_required", "Open this app through the tailnet address.")
            ctx.session = app.svc.sessions.get(self._cookie())
            budget = app.req_budget if ctx.session else app.anon_budget
            wait = budget.hit(ctx.session.user_id if ctx.session else ctx.client_key)
            if wait and path != "/healthz":
                raise AppError(429, "rate_limited", "Too many requests.", retry_after=int(wait))
            if route.csrf:
                self._check_origin(ctx)
            if route.auth:
                if ctx.session is None:
                    raise AuthError()
                if route.csrf:
                    token = self.headers.get("X-CSRF-Token") or ""
                    if not hmac.compare_digest(token.encode(), ctx.session.csrf.encode()):
                        app.svc.security("csrf_failed", session=ctx.session, request_id=ctx.request_id)
                        raise AppError(403, "csrf", "Your session token is invalid. Reload the page.")
                ctx.p = app.svc.principal(ctx.session, ctx.identity, ctx.request_id)
                if route.role != "viewer":
                    app.svc.require(ctx.p, route.role, ctx.request_id)
            if method == "POST":
                self._read_body(ctx, route)
            status, payload = route.handler(ctx, *args)
            self._send(status, payload, ctx)
        except AppError as exc:
            status = exc.status
            body = {"error": exc.code, "message": exc.message, **exc.extra}
            if isinstance(exc, AuthError) and ctx.session is not None:
                ctx.clear_cookie = True
            self._send(status, body, ctx)
        except JellyfinError as exc:
            status = 503 if exc.status in (502, 503) else 502
            self._send(status, {"error": "jellyfin", "message": "Jellyfin could not complete the request."}, ctx)
        except (ConnectionError, socket.timeout, TimeoutError):
            self.close_connection = True
            status = 499
        except Exception:
            status = 500
            app.svc.log("error", request_id=ctx.request_id, trace=traceback.format_exc(limit=6))
            self._send(500, {"error": "internal", "message": "Internal error.", "requestId": ctx.request_id}, ctx)
        finally:
            if not self.path.startswith("/healthz"):
                app.svc.log("request", request_id=ctx.request_id, method=method,
                    path=urllib.parse.urlsplit(self.path).path[:200], status=status,
                    user=ctx.session.username if ctx.session else None,
                    ms=int((time.monotonic() - started) * 1000))

    def _client_ip_key(self):
        """Rate-limit key for requests without a Tailscale identity."""
        ip = None
        if self.app.cfg.trust_proxy_headers:
            # The right-most entry is the one added by the proxy in front of us.
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            ip = xff[:64] if xff and IP_RE.fullmatch(xff) else None
        if ip is None and not self.app.cfg.socket_path and isinstance(self.client_address, tuple):
            ip = str(self.client_address[0])[:64]
        return "ip:" + ip if ip else "no-identity"

    def _cookie(self):
        header = self.headers.get("Cookie") or ""
        if len(header) > 8192:
            return None
        for part in header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                return value
        return None

    def _check_origin(self, ctx):
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        if origin != self.app.cfg.public_origin or (site is not None and site != "same-origin"):
            self.app.svc.security("origin_rejected", session=ctx.session, ts_login=ctx.identity,
                                  request_id=ctx.request_id)
            raise AppError(403, "forbidden", "Cross-site request rejected.")

    def _read_body(self, ctx, route):
        if self.headers.get("Transfer-Encoding"):
            raise AppError(411, "length_required", "Content-Length is required.")
        length = self.headers.get("Content-Length")
        if length is None or not length.isdigit():
            raise AppError(411, "length_required", "Content-Length is required.")
        length = int(length)
        if length > route.max_body:
            self.close_connection = True
            raise AppError(413, "too_large", "Request body is too large.")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ctx.content_type = ctype
        data = self.rfile.read(length) if length else b""
        self._body_read = True
        if len(data) != length:
            raise AppError(400, "bad_request", "Incomplete request body.")
        if route.body == "json":
            if ctype != "application/json":
                raise AppError(415, "unsupported_media_type", "JSON body required.")
            try:
                parsed = json.loads(data or b"{}", object_pairs_hook=_no_duplicates)
            except (ValueError, RecursionError):
                raise AppError(400, "bad_request", "Invalid JSON.") from None
            if not isinstance(parsed, dict):
                raise AppError(400, "bad_request", "JSON object required.")
            ctx.json = parsed
        else:
            if ctype not in ("image/jpeg", "image/png", "image/webp"):
                raise AppError(415, "unsupported_media_type", "Upload a JPEG, PNG or WebP image.")
            ctx.raw = data

    def _static(self, path):
        data, ctype, etag = self.app.static[path]
        # The start page on another port of the same host probes the icon with
        # a no-cors fetch; "same-origin" would make the browser reject it.
        corp = "same-site" if path in PROBE_ASSETS else "same-origin"
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self._headers(ctype, 0, extra={"ETag": etag, "Cache-Control": "no-cache"}, corp=corp)
            self.end_headers()
            return 304
        self.send_response(200)
        self._headers(ctype, len(data), extra={"ETag": etag, "Cache-Control": "no-cache"}, corp=corp)
        self.end_headers()
        self.wfile.write(data)
        return 200

    def _headers(self, ctype, length, extra=None, corp="same-origin"):
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Security-Policy", self.app.csp)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", corp)
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
        for k, v in (extra or {}).items():
            self.send_header(k, v)

    def _send(self, status, payload, ctx):
        extra = {}
        if isinstance(payload, tuple):  # image bytes
            data, ctype = payload
            extra["Cache-Control"] = "private, max-age=300"
        else:
            data = json.dumps(payload, ensure_ascii=False).encode()
            ctype = "application/json; charset=utf-8"
            extra["Cache-Control"] = "no-store"
        if ctx is not None:
            extra["X-Request-Id"] = ctx.request_id
            if ctx.set_cookie:
                extra["Set-Cookie"] = (f"{COOKIE}={ctx.set_cookie}; Path=/; Secure; HttpOnly; SameSite=Strict; "
                                       f"Max-Age={self.app.cfg.session_absolute_seconds}")
            elif ctx.clear_cookie:
                extra["Set-Cookie"] = f"{COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0"
        if self._unread_body():
            self.close_connection = True
            extra["Connection"] = "close"
        if status == 429 and isinstance(payload, dict) and payload.get("retry_after"):
            extra["Retry-After"] = str(payload["retry_after"])
        try:
            self.send_response(status)
            self._headers(ctype, len(data), extra)
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionError, socket.timeout, TimeoutError):
            self.close_connection = True


class _Bounded:
    """Reject connections beyond max_connections instead of spawning threads."""

    daemon_threads = True
    block_on_close = False

    def _setup_bound(self, limit):
        self._slots = threading.BoundedSemaphore(limit)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class UnixServer(_Bounded, socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    pass


class TCPServer(_Bounded, socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True


def make_server(cfg, service):
    app = App(cfg, service)
    handler = type("BoundHandler", (Handler,), {"app": app})
    if cfg.socket_path:
        path = Path(cfg.socket_path)
        if path.exists() or path.is_symlink():
            path.unlink()
        old = os.umask(0o117)  # socket mode 0660
        try:
            server = UnixServer(str(path), handler)
        finally:
            os.umask(old)
    else:
        server = TCPServer((cfg.listen_host, cfg.listen_port), handler)
    server._setup_bound(cfg.max_connections)
    return server, app
