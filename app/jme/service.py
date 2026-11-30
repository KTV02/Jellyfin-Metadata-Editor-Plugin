"""Authorization and metadata operations.

Every public method takes a Principal (an authenticated, currently allowlisted
user) and performs, in order: role check, item access check *as that user*
(Jellyfin enforces library, parental and tag restrictions), optional library
restriction from the allowlist, input validation, the review decision, and
only then a single allowlisted privileged call with the service API key.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass

from . import fields as F
from . import images as IMG
from .jellyfin import IMAGE_TYPES, JellyfinError, check_id
from .ratelimit import SlidingWindow
from .store import ROLE_RANK
from .sessions import Session

SINGLE_IMAGE_TYPES = ("Primary", "Thumb", "Logo", "Banner", "Art")
SEARCHABLE_TYPES = ("Movie", "Series")
BULK_TYPES = ("Series", "Season")
THUMB_WIDTHS = (160, 320, 480, 720, 1280)
IMAGE_MIME = {"image/jpeg", "image/png", "image/webp", "image/gif"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class AppError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


class AuthError(AppError):
    def __init__(self, message="Please sign in again."):
        super().__init__(401, "unauthenticated", message)


def _not_found():
    return AppError(404, "not_found", "Item not found or not accessible.")


@dataclass
class Principal:
    session: Session
    grant: dict

    @property
    def user_id(self):
        return self.session.user_id

    @property
    def username(self):
        return self.session.username

    @property
    def role(self):
        return self.grant["role"]

    def at_least(self, role):
        return ROLE_RANK[self.role] >= ROLE_RANK[role]


@dataclass
class Actor:
    user_id: str
    username: str
    tailscale_login: str | None
    view_user_id: str  # user whose visibility applies to privileged reads


class Service:
    def __init__(self, cfg, jf, store, sessions, log):
        self.cfg, self.jf, self.store, self.sessions, self.log = cfg, jf, store, sessions, log
        self._item_locks = [threading.Lock() for _ in range(64)]
        self._protected = (None, frozenset())
        self._users_cache = (None, {})
        # Login protection (failures only) and operation budgets.
        self.fail_user = SlidingWindow(5, 900)
        self.fail_ident = SlidingWindow(10, 900)
        self.fail_global = SlidingWindow(40, 900)
        self.login_ident = SlidingWindow(20, 900)
        self.write_budget = SlidingWindow(60, 60)
        self.search_budget = SlidingWindow(20, 60)
        self.upload_budget = SlidingWindow(10, 600)
        self.bulk_user = SlidingWindow(1, max(1, cfg.bulk_cooldown_seconds))
        self.bulk_global = SlidingWindow(4, 3600)
        self.security_log_budget = SlidingWindow(30, 60)

    # ------------------------------------------------------------------ audit
    def security(self, action, *, outcome="denied", session=None, username=None, ts_login=None,
                 item_id=None, detail=None, request_id=None):
        key = (session.user_id if session else (ts_login or "anon")) + ":" + action
        if self.security_log_budget.hit(key):
            return  # flood protection: the rate-limited event itself is still logged below
        self.log("security", action=action, outcome=outcome,
                 user=session.username if session else username, item=item_id, request_id=request_id)
        self.store.audit(category="security", action=action, outcome=outcome,
                         user_id=session.user_id if session else None,
                         username=session.username if session else username,
                         tailscale_login=session.tailscale_login if session else ts_login,
                         item_id=item_id, detail=json.dumps(detail) if detail else None,
                         request_id=request_id)

    def _change_audit(self, actor: Actor, action, outcome, item, *, fields=None, before=None,
                      after=None, detail=None, request_id=None, change_request_id=None,
                      reverts=None, artwork_blob=None):
        audit_id = self.store.audit(
            category="change", action=action, outcome=outcome, user_id=actor.user_id,
            username=actor.username, tailscale_login=actor.tailscale_login,
            item_id=item.get("Id"), item_name=self._display_name(item), item_type=item.get("Type"),
            fields=fields, before=before, after=after,
            detail=json.dumps(detail, ensure_ascii=False, sort_keys=True) if detail else None,
            request_id=request_id, change_request_id=change_request_id, reverts=reverts,
            artwork_blob=artwork_blob)
        self.log("change", action=action, outcome=outcome, user=actor.username, item=item.get("Id"),
                 fields=fields, audit_id=audit_id, request_id=request_id)
        return audit_id

    @staticmethod
    def _display_name(item):
        name = item.get("Name") or ""
        if item.get("Type") == "Episode":
            series = item.get("SeriesName") or ""
            s, e = item.get("ParentIndexNumber"), item.get("IndexNumber")
            code = f"S{s:02d}E{e:02d}" if isinstance(s, int) and isinstance(e, int) else ""
            return " ".join(x for x in (series, code, "–", name) if x)[:300]
        if item.get("Type") == "Season" and item.get("SeriesName"):
            return f"{item['SeriesName']} – {name}"[:300]
        return name[:300]

    # ------------------------------------------------------------------ login
    @staticmethod
    def _clean_username(value):
        if not isinstance(value, str):
            return None
        value = unicodedata.normalize("NFC", value).strip()
        if not 1 <= len(value) <= 128 or _CONTROL.search(value):
            return None
        return value

    def _jellyfin_user_names(self):
        ts, cache = self._users_cache
        if ts is not None and time.monotonic() - ts < 300:
            return cache
        try:
            cache = {u["Name"].casefold(): u["Id"] for u in self.jf.admin_users()}
        except JellyfinError:
            cache = {}
        self._users_cache = (time.monotonic(), cache)
        return cache

    def login(self, username, password, ts_login, client_key, request_id=None):
        started = time.monotonic()
        name = self._clean_username(username)
        if not isinstance(password, str) or len(password) > 1024:
            password = None
        ident = ts_login or client_key
        blocked = max(self.fail_ident.blocked_for("i:" + ident), self.fail_global.blocked_for("g"),
                      self.fail_user.blocked_for("u:" + name.casefold()) if name else 0)
        if not blocked:
            blocked = self.login_ident.hit("i:" + ident)
        if blocked:
            self.security("login_rate_limited", ts_login=ts_login, request_id=request_id)
            raise AppError(429, "rate_limited", "Too many sign-in attempts. Please wait and try again.",
                           retry_after=int(blocked))

        def fail(reason, *, known_user=None, message="Sign-in failed. Check your user name and password."):
            if name:
                self.fail_user.hit("u:" + name.casefold())
            self.fail_ident.hit("i:" + ident)
            self.fail_global.hit("g")
            # Record the attempted name only for real accounts, so passwords
            # typed into the user name field are never stored.
            shown = known_user or (name if name and name.casefold() in self._jellyfin_user_names() else "<unknown>")
            self.security("login_failed", username=shown, ts_login=ts_login, request_id=request_id,
                          detail={"reason": reason})
            delay = self.cfg.login_min_seconds - (time.monotonic() - started)
            if delay > 0:
                time.sleep(delay)
            return AppError(401, "login_failed", message)

        if name is None or password is None:
            raise fail("malformed")
        grant = self.store.find_grant_by_name(name)
        if grant is None:
            raise fail("not_allowlisted")
        if grant["tailscale_logins"] and (ts_login or "").casefold() not in grant["tailscale_logins"]:
            raise fail("tailscale_identity_not_permitted", known_user=grant["username"])
        try:
            jf_user = self.jf.admin_user(grant["user_id"])
        except JellyfinError as exc:
            if exc.status == 404:
                raise fail("jellyfin_user_missing", known_user=grant["username"])
            raise AppError(503, "jellyfin_unavailable", "Jellyfin is not reachable right now.")
        if jf_user.get("Name", "").casefold() != name.casefold():
            # The allowlist is keyed by Jellyfin user ID. The cached name is
            # stale (renamed account); refresh it but refuse this attempt.
            self.store.rename_grant(grant["user_id"], jf_user.get("Name", ""))
            raise fail("stale_username", known_user=grant["username"])
        policy = jf_user.get("Policy") or {}
        if policy.get("IsDisabled"):
            raise fail("jellyfin_user_disabled", known_user=jf_user["Name"])
        threshold = policy.get("LoginAttemptsBeforeLockout")
        if not isinstance(threshold, int) or threshold <= 0:
            threshold = 5 if policy.get("IsAdministrator") else 3
        if int(policy.get("InvalidLoginAttemptCount") or 0) >= threshold - 1:
            # Never be the request that locks a Jellyfin account.
            raise fail("lockout_guard", known_user=jf_user["Name"],
                       message="This account had several failed sign-ins. Sign in to Jellyfin directly once, "
                               "or ask the administrator, then try again.")
        device_id = "jme-" + hashlib.sha256(f"{grant['user_id']}|{ts_login or ''}".encode()).hexdigest()[:20]
        try:
            auth = self.jf.authenticate(name, password, device_id, "Metadata Editor")
        except JellyfinError as exc:
            if exc.status in (400, 401, 403):
                raise fail("bad_credentials", known_user=jf_user["Name"])
            raise AppError(503, "jellyfin_unavailable", "Jellyfin is not reachable right now.")
        token = (auth or {}).get("AccessToken") or ""
        user = (auth or {}).get("User") or {}
        if user.get("Id") != grant["user_id"] or not token.isalnum():
            if token.isalnum():
                self.jf.logout(token, device_id)
            raise fail("identity_mismatch", known_user=jf_user["Name"])
        self.fail_user.reset("u:" + name.casefold())
        raw, session, evicted = self.sessions.create(
            user_id=user["Id"], username=user.get("Name", name), token=token, device_id=device_id,
            tailscale_login=ts_login, is_admin=bool((user.get("Policy") or {}).get("IsAdministrator")))
        for old in evicted:
            if old.device_id != device_id:
                self.jf.logout(old.token, old.device_id)
        self.security("login", outcome="success", session=session, request_id=request_id)
        return raw, session

    def logout(self, session: Session, request_id=None):
        self.sessions.destroy(session)
        self.jf.logout(session.token, session.device_id)
        self.security("logout", outcome="success", session=session, request_id=request_id)

    def end_session(self, session: Session, reason, request_id=None):
        self.sessions.destroy(session)
        self.jf.logout(session.token, session.device_id)
        self.security(reason, session=session, request_id=request_id)

    def principal(self, session: Session, ts_login, request_id=None) -> Principal:
        """Re-authorize on every request so revocation takes effect immediately."""
        grant = self.store.get_grant(session.user_id)
        if grant is None:
            self.end_session(session, "session_revoked", request_id)
            raise AuthError("Your access to the metadata editor has been revoked.")
        if (self.cfg.require_tailscale_identity or session.tailscale_login) and ts_login != session.tailscale_login:
            self.end_session(session, "session_identity_mismatch", request_id)
            raise AuthError()
        if grant["tailscale_logins"] and (ts_login or "").casefold() not in grant["tailscale_logins"]:
            self.end_session(session, "session_identity_not_permitted", request_id)
            raise AuthError()
        if time.monotonic() - session.last_validated > self.cfg.token_revalidate_seconds:
            try:
                me = self.jf.me(session.token, session.device_id)
            except JellyfinError as exc:
                if exc.status in (401, 403):
                    self.end_session(session, "jellyfin_session_invalid", request_id)
                    raise AuthError()
                raise AppError(503, "jellyfin_unavailable", "Jellyfin is not reachable right now.")
            if (me or {}).get("Id") != session.user_id or ((me or {}).get("Policy") or {}).get("IsDisabled"):
                self.end_session(session, "jellyfin_user_disabled", request_id)
                raise AuthError()
            session.last_validated = time.monotonic()
        return Principal(session, grant)

    def require(self, p: Principal, role, request_id=None):
        if not p.at_least(role):
            self.security("forbidden_role", session=p.session, request_id=request_id,
                          detail={"needed": role, "role": p.role})
            raise AppError(403, "forbidden", "Your role does not allow this action.")

    # ------------------------------------------------------------- access
    def _user_call(self, p: Principal, fn, *args, **kw):
        try:
            return fn(p.session.token, *args, **kw)
        except JellyfinError as exc:
            if exc.status == 401:
                self.end_session(p.session, "jellyfin_session_invalid")
                raise AuthError()
            raise

    def access(self, p: Principal, item_id, request_id=None, *, types=F.ALLOWED_ITEM_TYPES):
        """Return the user's view of the item or raise 404. Never trusts the client."""
        try:
            check_id(item_id)
        except ValueError:
            raise AppError(400, "bad_request", "Invalid item id.") from None
        s = p.session
        cached = s.access.get(item_id)
        now = time.monotonic()
        if cached and cached[0] > now:
            dto, ancestors = cached[1], cached[2]
        else:
            try:
                dto = self._user_call(p, self.jf.user_item, s.user_id, s.device_id, item_id)
            except JellyfinError as exc:
                if exc.status in (400, 403, 404):
                    self.security("item_access_denied", session=s, item_id=item_id, request_id=request_id)
                    raise _not_found() from None
                raise
            ancestors = None
            s.remember(s.access, item_id, (now + 120, dto, ancestors))
        if not dto or dto.get("Id") != item_id or dto.get("Type") not in types:
            raise _not_found()
        libraries = p.grant["library_ids"]
        if libraries:
            if ancestors is None:
                anc = self._user_call(p, self.jf.user_ancestors, s.user_id, s.device_id, item_id) or []
                ancestors = frozenset(a.get("Id") for a in anc if a.get("Id"))
                s.remember(s.access, item_id, (now + 120, dto, ancestors))
            if not ancestors & set(libraries):
                self.security("library_restricted", session=s, item_id=item_id, request_id=request_id)
                raise _not_found()
        return dto

    def _lock(self, item_id):
        return self._item_locks[int(item_id[:4], 16) % len(self._item_locks)]

    def _needs_review(self, p: Principal, operation, sensitive=False):
        if p.role == "reviewer":
            return False
        return bool(p.grant["review_required"] or operation in self.cfg.review_required_operations or sensitive)

    def _budget(self, window, p, what):
        wait = window.hit(p.user_id)
        if wait:
            raise AppError(429, "rate_limited", f"Too many {what}. Please wait a moment.", retry_after=int(wait))

    def protected_tags(self):
        ts, tags = self._protected
        if ts is not None and time.monotonic() - ts < 300:
            return tags
        found = {t.casefold() for t in self.cfg.protected_tags}
        try:
            for user in self.jf.admin_users():
                pol = user.get("Policy") or {}
                found |= {t.casefold() for t in (pol.get("BlockedTags") or []) + (pol.get("AllowedTags") or [])}
        except JellyfinError:
            if not tags:
                raise AppError(503, "jellyfin_unavailable", "Jellyfin is not reachable right now.")
            found |= set(tags)
        self._protected = (time.monotonic(), frozenset(found))
        return self._protected[1]

    # --------------------------------------------------------------- browse
    def libraries(self, p: Principal):
        s = p.session
        views = (self._user_call(p, self.jf.user_views, s.user_id, s.device_id) or {}).get("Items", [])
        allowed = set(p.grant["library_ids"])
        return [{"id": v["Id"], "name": v.get("Name"), "type": v.get("CollectionType"),
                 "hasImage": "Primary" in (v.get("ImageTags") or {})}
                for v in views if v.get("CollectionType") in ("movies", "tvshows")
                and (not allowed or v.get("Id") in allowed)]

    @staticmethod
    def _summary(it):
        return {"id": it.get("Id"), "name": it.get("Name"), "type": it.get("Type"),
                "year": it.get("ProductionYear"), "seriesName": it.get("SeriesName"),
                "seasonName": it.get("SeasonName"), "index": it.get("IndexNumber"),
                "parentIndex": it.get("ParentIndexNumber"),
                "hasImage": "Primary" in (it.get("ImageTags") or {})}

    def browse(self, p: Principal, *, library_id=None, search=None, start=0, limit=48, types=None):
        s = p.session
        if search is not None:
            search = unicodedata.normalize("NFC", search).strip()
            if len(search) > 100 or _CONTROL.search(search):
                raise AppError(400, "bad_request", "Search text is too long.")
            search = search or None
        allowed_types = {"Movie", "Series", "Season", "Episode"}
        types = [t for t in (types or ["Movie", "Series"]) if t in allowed_types] or ["Movie", "Series"]
        if not isinstance(start, int) or not 0 <= start <= 100000 or not 1 <= limit <= 100:
            raise AppError(400, "bad_request", "Invalid paging.")
        if library_id:
            if library_id not in {lib["id"] for lib in self.libraries(p)}:
                raise _not_found()
        elif p.grant["library_ids"] and not search:
            raise AppError(400, "bad_request", "Choose a library.")
        data = self._user_call(p, self.jf.user_items, s.user_id, s.device_id, parent_id=library_id,
                               search=search, types=types, start=start, limit=limit) or {}
        items = [it for it in data.get("Items", []) if it.get("Type") in allowed_types]
        if p.grant["library_ids"] and not library_id:
            items = [it for it in items if self._safe_access(p, it["Id"])]
        else:
            now = time.monotonic()
            for it in items:  # results came from the user's own query: cache visibility
                if it.get("Id") not in s.access:
                    s.remember(s.access, it["Id"], (now + 120, it, None))
        return {"items": [self._summary(it) for it in items],
                "total": int(data.get("TotalRecordCount") or 0), "start": start}

    def _safe_access(self, p, item_id):
        try:
            self.access(p, item_id)
            return True
        except AppError:
            return False

    def children(self, p: Principal, item_id):
        item = self.access(p, item_id)
        s = p.session
        if item["Type"] == "Series":
            data = self._user_call(p, self.jf.seasons, s.user_id, s.device_id, item_id)
        elif item["Type"] == "Season":
            series = item.get("SeriesId")
            if not series:
                return {"items": []}
            data = self._user_call(p, self.jf.episodes, s.user_id, s.device_id, series, item_id)
        else:
            return {"items": []}
        items = [it for it in (data or {}).get("Items", []) if it.get("Type") in ("Season", "Episode")]
        now = time.monotonic()
        for it in items:
            s.remember(s.access, it["Id"], (now + 120, it, None))
        return {"items": [self._summary(it) for it in items]}

    def image(self, p: Principal, item_id, image_type, index, width):
        if image_type not in IMAGE_TYPES:
            raise AppError(400, "bad_request", "Unsupported image type.")
        try:
            self.access(p, item_id)
        except AppError:
            if not self._is_library(p, item_id):
                raise
        width = next((w for w in THUMB_WIDTHS if w >= (width or 0)), THUMB_WIDTHS[-1])
        try:
            data, ctype = self.jf.admin_get_image(item_id, image_type, index, max_width=width,
                                                  max_bytes=10 * 1024 * 1024)
        except JellyfinError as exc:
            if exc.status == 404:
                raise _not_found() from None
            raise
        ctype = (ctype or "").split(";")[0].strip().lower()
        if ctype not in IMAGE_MIME:
            raise AppError(502, "bad_upstream", "Unexpected image type from Jellyfin.")
        return data, ctype

    def _is_library(self, p, item_id):
        try:
            check_id(item_id)
        except ValueError:
            return False
        return item_id in {lib["id"] for lib in self.libraries(p)}

    # ------------------------------------------------------------ item view
    def _editable(self, admin_dto):
        try:
            info = self.jf.admin_metadata_editor(admin_dto["Id"]) or {}
            keys = {e.get("Key") for e in info.get("ExternalIdInfos") or [] if e.get("Key")}
        except JellyfinError:
            keys = None
        return F.fields_for(admin_dto["Type"], keys)

    def _admin_item(self, item_id, user_id):
        try:
            dto = self.jf.admin_item(item_id, user_id)
        except JellyfinError as exc:
            if exc.status == 404:
                raise _not_found() from None
            raise
        if not dto or dto.get("Id") != item_id or dto.get("Type") not in F.ALLOWED_ITEM_TYPES:
            raise _not_found()
        return dto

    def _images(self, item_id):
        try:
            infos = self.jf.admin_image_infos(item_id) or []
        except JellyfinError:
            return []
        return [{"type": i.get("ImageType"), "index": i.get("ImageIndex"), "width": i.get("Width"),
                 "height": i.get("Height"), "size": i.get("Size")}
                for i in infos if i.get("ImageType") in IMAGE_TYPES]

    def _external_links(self, dto):
        links = []
        for link in dto.get("ExternalUrls") or []:
            url = link.get("Url") or ""
            parts = urllib.parse.urlsplit(url)
            if parts.scheme == "https" and parts.hostname and len(url) < 500:
                links.append({"name": (link.get("Name") or parts.hostname)[:40], "url": url})
        return links[:8]

    def item_view(self, p: Principal, item_id):
        user_dto = self.access(p, item_id)
        dto = self._admin_item(item_id, p.user_id)
        names = self._editable(dto)
        typ = dto["Type"]
        can_edit = p.at_least("editor")
        review = sorted(op for op in ("update", "identify", "refresh", "refresh_bulk", "image_upload",
                                      "image_remote", "image_delete", "revert") if self._needs_review(p, op))
        warnings = []
        if typ == "Series":
            warnings.append("Changing tags or the item lock on a series also applies to its seasons and episodes.")
        if typ == "Episode":
            warnings.append("Season and episode numbers change only Jellyfin's metadata, not file names. "
                            "Lock the item so a refresh does not undo the correction.")
        jf_link = (f"{self.cfg.jellyfin_public_url}/web/#/details?id={item_id}"
                   if self.cfg.jellyfin_public_url else None)
        return {
            "item": {**self._summary({**user_dto, **{k: dto.get(k) for k in ("Name", "ProductionYear", "IndexNumber", "ParentIndexNumber")}}),
                     "seriesId": dto.get("SeriesId"), "seasonId": dto.get("SeasonId"),
                     "links": self._external_links(dto), "jellyfin": jf_link,
                     "dateLastSaved": dto.get("DateLastSaved")},
            "fields": F.field_specs(names),
            "order": names,
            "values": F.extract(dto, names),
            "images": self._images(item_id),
            "imageTypes": list(IMAGE_TYPES),
            "can": {"edit": can_edit, "identify": can_edit and typ in SEARCHABLE_TYPES,
                    "refresh": can_edit, "bulk": typ in BULK_TYPES, "artwork": can_edit,
                    "review": p.role == "reviewer"},
            "reviewRequired": review,
            "warnings": warnings,
        }

    # ------------------------------------------------------------- updates
    def update(self, p: Principal, item_id, raw_changes, *, preview, reason="", request_id=None):
        self.require(p, "editor", request_id)
        self.access(p, item_id, request_id)
        dto = self._admin_item(item_id, p.user_id)
        names = self._editable(dto)
        try:
            validated = F.validate_changes(dto["Type"], names, raw_changes)
        except F.ValidationError as exc:
            if "not an editable field" in exc.message or "cannot be edited" in exc.message:
                self.security("field_not_allowed", session=p.session, item_id=item_id, request_id=request_id,
                              detail={"field": exc.field})
            raise AppError(400, "invalid", exc.message, field=exc.field) from None
        current = F.extract(dto, names)
        conflicts = [f for f, (old, _new) in validated.items()
                     if not F.is_missing(old) and not F.same(old, current[f])]
        effective = {f: new for f, (_old, new) in validated.items() if not F.same(new, current[f])}
        diff = [{"field": f, "label": F.FIELDS[f].label, "from": current[f], "to": v} for f, v in effective.items()]
        warnings = self._update_warnings(dto, effective, current)
        sensitive = self._touches_protected_tags(current.get("Tags"), effective.get("Tags"))
        needs_review = self._needs_review(p, "update", sensitive)
        if preview:
            return {"diff": diff, "warnings": warnings, "conflicts": conflicts, "reviewRequired": needs_review,
                    "current": {f: current[f] for f in validated}}
        if conflicts:
            raise AppError(409, "conflict", "This item was changed by someone else. Review the current values.",
                           conflicts=conflicts, current={f: current[f] for f in validated})
        if not effective:
            raise AppError(400, "no_changes", "There are no changes to save.")
        self._budget(self.write_budget, p, "changes")
        payload = {"changes": {f: {"from": current[f], "to": v} for f, v in effective.items()}}
        if needs_review:
            return self._queue(p, dto, "update", payload, diff, reason)
        return self._do_update(self._actor(p), dto["Id"], payload, request_id=request_id)

    def _update_warnings(self, dto, effective, current):
        out = []
        if dto["Type"] == "Series" and ("Tags" in effective or "LockData" in effective):
            out.append("This change also applies to all seasons and episodes of the series.")
        if self._touches_protected_tags(current.get("Tags"), effective.get("Tags")):
            out.append("A tag used by Jellyfin parental controls is changed. A reviewer must approve this.")
        if any(f in effective for f in ("IndexNumber", "ParentIndexNumber", "IndexNumberEnd")) \
                and not (effective.get("LockData", current.get("LockData"))):
            out.append("Without locking the item, a later metadata refresh may restore the old numbers.")
        return out

    def _touches_protected_tags(self, old, new):
        if new is None:
            return False
        changed = {t.casefold() for t in set(old or []) ^ set(new)}
        return bool(changed & self.protected_tags())

    @staticmethod
    def _actor(p: Principal):
        return Actor(p.user_id, p.username, p.session.tailscale_login, p.user_id)

    def _do_update(self, actor, item_id, payload, *, request_id=None, cr_id=None, reverts=None,
                   force=False, action="update", approved_by=None):
        with self._lock(item_id):
            dto = self._admin_item(item_id, actor.view_user_id)
            names = self._editable(dto)
            changes = payload["changes"]
            try:
                validated = F.validate_changes(dto["Type"], names, changes)
            except F.ValidationError as exc:
                raise AppError(400, "invalid", exc.message, field=exc.field) from None
            current = F.extract(dto, names)
            if not force:
                stale = [f for f, (old, _n) in validated.items() if not F.is_missing(old) and not F.same(old, current[f])]
                if stale:
                    raise AppError(409, "conflict", "This item was changed in the meantime.",
                                   conflicts=stale, current={f: current[f] for f in validated})
            new_values = {f: new for f, (_o, new) in validated.items()}
            before = {f: current[f] for f in new_values}
            detail = {"approvedBy": approved_by} if approved_by else None
            try:
                self.jf.admin_update_item(item_id, F.apply_to_dto(dto, new_values))
            except JellyfinError as exc:
                self._change_audit(actor, action, "failed", dto, fields=list(new_values), before=before,
                                   after=new_values, detail={**(detail or {}), "status": exc.status},
                                   request_id=request_id, change_request_id=cr_id, reverts=reverts)
                raise AppError(502, "jellyfin_rejected", "Jellyfin did not accept the change.") from None
            after_dto = self._admin_item(item_id, actor.view_user_id)
            after = F.extract(after_dto, list(new_values))
            differing = [f for f in new_values if not F.same(after[f], new_values[f])]
            outcome = "applied" if not differing else "applied_with_differences"
            if differing:
                detail = {**(detail or {}), "differences": differing}
            audit_id = self._change_audit(actor, action, outcome, after_dto, fields=list(new_values),
                                          before=before, after=after, detail=detail, request_id=request_id,
                                          change_request_id=cr_id, reverts=reverts)
            for s in self.sessions.all():
                s.access.pop(item_id, None)
            return {"status": outcome, "auditId": audit_id, "values": F.extract(after_dto, names),
                    "differences": differing}

    # ----------------------------------------------------------- refreshes
    def refresh(self, p: Principal, item_id, *, full, replace_images, confirm=None, reason="", request_id=None):
        self.require(p, "editor", request_id)
        item = self.access(p, item_id, request_id)
        if not isinstance(full, bool) or not isinstance(replace_images, bool):
            raise AppError(400, "invalid", "Invalid refresh options.")
        bulk = item["Type"] in BULK_TYPES
        payload = {"full": full, "replace_images": replace_images, "bulk": bulk}
        if bulk:
            s = p.session
            count = self._user_call(p, self.jf.count_episodes, s.user_id, s.device_id, item_id)
            payload["episodes"] = count
            if count > self.cfg.bulk_max_episodes:
                raise AppError(400, "too_large", f"This refresh would affect {count} episodes; "
                               f"the limit is {self.cfg.bulk_max_episodes}.", episodes=count)
            if not isinstance(confirm, str) or confirm.strip().casefold() != (item.get("Name") or "").strip().casefold():
                raise AppError(428, "confirmation_required",
                               f"Type the name to confirm a refresh of {count} episodes.",
                               episodes=count, confirmName=item.get("Name"))
        op = "refresh_bulk" if bulk else "refresh"
        self._budget(self.write_budget, p, "changes")
        if self._needs_review(p, op):
            summary = [{"field": "refresh", "label": "Refresh", "from": None,
                        "to": ("Replace all metadata" if full else "Find missing metadata")
                        + (", replace images" if replace_images else "")
                        + (f" ({payload.get('episodes')} episodes)" if bulk else "")}]
            return self._queue(p, item, op, payload, summary, reason)
        return self._do_refresh(self._actor(p), item_id, payload, request_id=request_id, user_key=p.user_id)

    def _do_refresh(self, actor, item_id, payload, *, request_id=None, cr_id=None, user_key=None, approved_by=None):
        dto = self._admin_item(item_id, actor.view_user_id)
        op = "refresh_bulk" if payload["bulk"] else "refresh"
        if payload["bulk"]:
            if self.cfg.bulk_refuse_while_transcoding:
                try:
                    busy = self.jf.admin_active_transcodes()
                except JellyfinError:
                    busy = 1
                if busy:
                    raise AppError(409, "busy", "Jellyfin is transcoding for a viewer right now. "
                                   "Please start the series refresh later.")
            wait = self.bulk_user.hit(user_key or actor.user_id) or self.bulk_global.hit("g")
            if wait:
                raise AppError(429, "rate_limited", "A series or season refresh was started recently. "
                               "Please wait before starting another.", retry_after=int(wait))
        names = self._editable(dto)
        before = F.extract(dto, names)
        detail = {k: payload[k] for k in ("full", "replace_images", "episodes") if k in payload}
        if approved_by:
            detail["approvedBy"] = approved_by
        try:
            self.jf.admin_refresh(item_id, full=payload["full"], replace_images=payload["replace_images"])
        except JellyfinError as exc:
            self._change_audit(actor, op, "failed", dto, before=before, detail={**detail, "status": exc.status},
                               request_id=request_id, change_request_id=cr_id)
            raise AppError(502, "jellyfin_rejected", "Jellyfin did not accept the refresh.") from None
        audit_id = self._change_audit(actor, op, "queued", dto, fields=names, before=before, detail=detail,
                                      request_id=request_id, change_request_id=cr_id)
        return {"status": "queued", "auditId": audit_id}

    # ------------------------------------------------------------ identify
    def _clean_text(self, value, max_len, field):
        if value is None:
            return None
        if not isinstance(value, str):
            raise AppError(400, "invalid", f"{field} must be text.")
        value = unicodedata.normalize("NFC", value).strip()
        if len(value) > max_len or _CONTROL.search(value):
            raise AppError(400, "invalid", f"{field} is invalid.")
        return value or None

    def _allowed_image_url(self, url):
        if not isinstance(url, str) or len(url) > 1000:
            return None
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or parts.username or parts.password or parts.port not in (None, 443):
            return None
        host = (parts.hostname or "").lower()
        return url if host in self.cfg.remote_image_hosts else None

    def identify_search(self, p: Principal, item_id, query, request_id=None):
        self.require(p, "editor", request_id)
        item = self.access(p, item_id, request_id, types=SEARCHABLE_TYPES)
        if not isinstance(query, dict):
            raise AppError(400, "invalid", "Invalid search.")
        name = self._clean_text(query.get("name"), 200, "Title")
        year = query.get("year")
        if year not in (None, ""):
            try:
                year = F.FIELDS["ProductionYear"].validate("year", year)
            except F.ValidationError as exc:
                raise AppError(400, "invalid", exc.message) from None
        else:
            year = None
        provider_ids = {}
        for key, value in (query.get("providerIds") or {}).items():
            if key not in F.PROVIDER_PATTERNS or value in (None, ""):
                continue
            if not isinstance(value, str) or not F.PROVIDER_PATTERNS[key].fullmatch(value.strip()):
                raise AppError(400, "invalid", f"{key} ID has an invalid format.")
            provider_ids[key] = value.strip()
        if not name and not provider_ids:
            raise AppError(400, "invalid", "Enter a title or a provider ID.")
        self._budget(self.search_budget, p, "searches")
        info = {"Name": name, "Year": year, "ProviderIds": provider_ids}
        return {"results": self._search_candidates(p, item_id, item["Type"], info)}

    def imdb_lookup(self, p: Principal, item_id, imdb_id, request_id=None):
        """Find the provider records for one IMDb ID, to sync the item from them.

        Only the IMDb ID is sent, so the title cannot pull in a different match.
        Results that name a different IMDb ID are dropped; the requested ID is
        attached to the rest (TheMovieDb omits it in find-by-IMDb results), so it
        is kept when the match is applied."""
        self.require(p, "editor", request_id)
        item = self.access(p, item_id, request_id, types=SEARCHABLE_TYPES)
        imdb_id = imdb_id.strip() if isinstance(imdb_id, str) else ""
        if not F.PROVIDER_PATTERNS["Imdb"].fullmatch(imdb_id):
            raise AppError(400, "invalid", "Enter an IMDb ID such as tt0133093.")
        self._budget(self.search_budget, p, "searches")
        results = self._search_candidates(p, item_id, item["Type"], {"ProviderIds": {"Imdb": imdb_id}}, imdb=imdb_id)
        return {"imdb": imdb_id, "results": results}

    def _search_candidates(self, p, item_id, item_type, info, imdb=None):
        s = p.session
        try:
            results = self._user_call(p, self.jf.remote_search, s.device_id, item_type, item_id, info) or []
        except JellyfinError:
            raise AppError(502, "search_failed", "The metadata search failed. Try again later.") from None
        out = []
        for r in results[:25]:
            if not isinstance(r, dict):
                continue
            ids = {str(k)[:40]: str(v)[:60] for k, v in (r.get("ProviderIds") or {}).items()
                   if isinstance(k, str) and isinstance(v, (str, int)) and v != ""}
            if imdb is not None:
                if ids.get("Imdb", imdb) != imdb:
                    continue
                ids["Imdb"] = imdb
            candidate = {
                "Name": str(r.get("Name") or "")[:300], "ProviderIds": ids,
                "ProductionYear": r.get("ProductionYear") if isinstance(r.get("ProductionYear"), int) else None,
                "PremiereDate": r.get("PremiereDate") if isinstance(r.get("PremiereDate"), str) else None,
                "ImageUrl": self._allowed_image_url(r.get("ImageUrl")),
                "SearchProviderName": str(r.get("SearchProviderName") or "")[:60],
                "Overview": str(r.get("Overview") or "")[:2000] or None,
            }
            cid = secrets.token_urlsafe(9)
            s.remember(s.candidates, cid, (item_id, candidate, "imdb" if imdb else "search"), limit=100)
            out.append({"id": cid, "name": candidate["Name"], "year": candidate["ProductionYear"],
                        "date": (candidate["PremiereDate"] or "")[:10] or None,
                        "providerIds": ids, "provider": candidate["SearchProviderName"],
                        "image": candidate["ImageUrl"], "overview": (candidate["Overview"] or "")[:600]})
        return out

    def identify_apply(self, p: Principal, item_id, candidate_id, replace_images, reason="", request_id=None):
        self.require(p, "editor", request_id)
        item = self.access(p, item_id, request_id, types=SEARCHABLE_TYPES)
        found = p.session.candidates.get(candidate_id) if isinstance(candidate_id, str) else None
        if not found or found[0] != item_id:
            raise AppError(400, "invalid", "Search again and pick one of the results.")
        if not isinstance(replace_images, bool):
            raise AppError(400, "invalid", "Invalid options.")
        candidate = found[1]
        self._budget(self.write_budget, p, "changes")
        payload = {"candidate": candidate, "replace_images": replace_images,
                   "via": found[2] if len(found) > 2 else "search"}
        if self._needs_review(p, "identify"):
            label = "Sync from IMDb ID" if payload["via"] == "imdb" else "Identify as"
            summary = [{"field": "identify", "label": label, "from": item.get("Name"),
                        "to": f"{candidate['Name']} ({candidate.get('ProductionYear') or '?'}) "
                              + ", ".join(f"{k} {v}" for k, v in candidate["ProviderIds"].items())}]
            return self._queue(p, item, "identify", payload, summary, reason)
        return self._do_identify(self._actor(p), item_id, payload, request_id=request_id)

    def _do_identify(self, actor, item_id, payload, *, request_id=None, cr_id=None, approved_by=None):
        dto = self._admin_item(item_id, actor.view_user_id)
        names = self._editable(dto)
        before = F.extract(dto, names)
        candidate = dict(payload["candidate"])
        candidate["ImageUrl"] = self._allowed_image_url(candidate.get("ImageUrl"))
        detail = {"name": candidate.get("Name"), "year": candidate.get("ProductionYear"),
                  "providerIds": candidate.get("ProviderIds"), "replace_images": payload["replace_images"],
                  "via": payload.get("via", "search")}
        if approved_by:
            detail["approvedBy"] = approved_by
        try:
            self.jf.admin_apply_search_result(item_id, candidate, payload["replace_images"])
        except JellyfinError as exc:
            self._change_audit(actor, "identify", "failed", dto, before=before,
                               detail={**detail, "status": exc.status}, request_id=request_id, change_request_id=cr_id)
            raise AppError(502, "jellyfin_rejected", "Jellyfin did not accept the identification.") from None
        audit_id = self._change_audit(actor, "identify", "queued", dto, fields=names, before=before,
                                      detail=detail, request_id=request_id, change_request_id=cr_id)
        for s in self.sessions.all():
            s.access.pop(item_id, None)
        return {"status": "queued", "auditId": audit_id}

    # ------------------------------------------------------------- artwork
    def _check_image_type(self, image_type, index):
        if image_type not in IMAGE_TYPES:
            raise AppError(400, "invalid", "Unsupported image type.")
        if index is not None:
            if image_type != "Backdrop" or not isinstance(index, int) or not 0 <= index <= 50:
                raise AppError(400, "invalid", "Invalid image index.")

    def remote_images(self, p: Principal, item_id, image_type, start, request_id=None):
        self.require(p, "editor", request_id)
        self.access(p, item_id, request_id)
        self._check_image_type(image_type, None)
        if not isinstance(start, int) or not 0 <= start <= 1000:
            raise AppError(400, "invalid", "Invalid paging.")
        self._budget(self.search_budget, p, "searches")
        s = p.session
        try:
            data = self._user_call(p, self.jf.remote_images, s.device_id, item_id, image_type, start, 24) or {}
        except JellyfinError:
            raise AppError(502, "search_failed", "Artwork providers did not respond. Try again later.") from None
        out = []
        for img in data.get("Images") or []:
            url = self._allowed_image_url(img.get("Url"))
            if not url:
                continue
            cid = secrets.token_urlsafe(9)
            provider = str(img.get("ProviderName") or "")[:60]
            s.remember(s.images, cid, (item_id, image_type, url, provider), limit=300)
            out.append({"id": cid, "thumb": self._allowed_image_url(img.get("ThumbnailUrl")) or url,
                        "width": img.get("Width"), "height": img.get("Height"), "provider": provider,
                        "language": str(img.get("Language") or "")[:10] or None,
                        "rating": img.get("CommunityRating") if isinstance(img.get("CommunityRating"), (int, float)) else None})
        return {"images": out, "total": int(data.get("TotalRecordCount") or 0), "start": start}

    def remote_image_apply(self, p: Principal, item_id, candidate_id, reason="", request_id=None):
        self.require(p, "editor", request_id)
        item = self.access(p, item_id, request_id)
        found = p.session.images.get(candidate_id) if isinstance(candidate_id, str) else None
        if not found or found[0] != item_id:
            raise AppError(400, "invalid", "Load the artwork list again and pick an image.")
        _, image_type, url, provider = found
        self._budget(self.write_budget, p, "changes")
        payload = {"image_type": image_type, "url": url, "provider": provider}
        if self._needs_review(p, "image_remote"):
            summary = [{"field": "image", "label": f"{image_type} image", "from": None, "to": f"{provider} image",
                        "image": url}]
            return self._queue(p, item, "image_remote", payload, summary, reason)
        return self._do_image_remote(self._actor(p), item_id, payload, request_id=request_id)

    def _backup_image(self, item_id, image_type, index):
        """Save the current image so the change can be reverted."""
        if image_type == "Backdrop" and index is None:
            return None  # adding a backdrop does not replace an existing one
        try:
            data, ctype = self.jf.admin_get_image(item_id, image_type, index)
        except JellyfinError:
            return None
        ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get((ctype or "").split(";")[0])
        if not ext or not data:
            return None
        return self.store.save_blob(data, ext)

    def _do_image_remote(self, actor, item_id, payload, *, request_id=None, cr_id=None, approved_by=None):
        dto = self._admin_item(item_id, actor.view_user_id)
        image_type = payload["image_type"]
        url = self._allowed_image_url(payload["url"])
        if not url or image_type not in IMAGE_TYPES:
            raise AppError(400, "invalid", "This image source is not allowed.")
        with self._lock(item_id):
            blob = self._backup_image(item_id, image_type, None)
            detail = {"type": image_type, "provider": payload.get("provider"), "source": url,
                      **({"approvedBy": approved_by} if approved_by else {})}
            try:
                self.jf.admin_download_remote_image(item_id, image_type, url)
            except JellyfinError as exc:
                self._change_audit(actor, "image_remote", "failed", dto, fields=[f"image.{image_type}"],
                                   detail={**detail, "status": exc.status}, request_id=request_id, change_request_id=cr_id)
                raise AppError(502, "jellyfin_rejected", "Jellyfin could not download this image.") from None
            audit_id = self._change_audit(actor, "image_remote", "applied", dto, fields=[f"image.{image_type}"],
                                          detail=detail, request_id=request_id, change_request_id=cr_id,
                                          artwork_blob=blob)
        return {"status": "applied", "auditId": audit_id, "images": self._images(item_id)}

    def upload_image(self, p: Principal, item_id, image_type, index, data, content_type, reason="", request_id=None):
        self.require(p, "editor", request_id)
        item = self.access(p, item_id, request_id)
        self._check_image_type(image_type, index)
        self._budget(self.upload_budget, p, "uploads")
        try:
            info, cleaned = IMG.validate(data, content_type, max_bytes=self.cfg.upload_max_bytes)
        except IMG.ImageError as exc:
            raise AppError(400, "invalid_image", str(exc)) from None
        payload = {"image_type": image_type, "index": index, "mime": info.mime, "width": info.width,
                   "height": info.height, "bytes": len(cleaned), "sha256": hashlib.sha256(cleaned).hexdigest()}
        if self._needs_review(p, "image_upload"):
            blob = self.store.save_blob(cleaned, {"jpeg": "jpg", "png": "png", "webp": "webp"}[info.kind])
            summary = [{"field": "image", "label": f"{image_type} image", "from": None,
                        "to": f"Uploaded {info.width}×{info.height} {info.kind.upper()}"}]
            return self._queue(p, item, "image_upload", payload, summary, reason, blob=blob)
        return self._do_image_upload(self._actor(p), item_id, payload, cleaned, request_id=request_id)

    def _do_image_upload(self, actor, item_id, payload, data, *, request_id=None, cr_id=None,
                         approved_by=None, reverts=None, action="image_upload"):
        dto = self._admin_item(item_id, actor.view_user_id)
        image_type, index = payload["image_type"], payload.get("index")
        self._check_image_type(image_type, index)
        with self._lock(item_id):
            blob = self._backup_image(item_id, image_type, index)
            detail = {k: payload[k] for k in ("image_type", "index", "width", "height", "bytes", "sha256") if k in payload}
            if approved_by:
                detail["approvedBy"] = approved_by
            try:
                self.jf.admin_set_image(item_id, image_type, data, payload["mime"], index)
            except JellyfinError as exc:
                self._change_audit(actor, action, "failed", dto, fields=[f"image.{image_type}"],
                                   detail={**detail, "status": exc.status}, request_id=request_id,
                                   change_request_id=cr_id, reverts=reverts)
                raise AppError(502, "jellyfin_rejected", "Jellyfin did not accept the image.") from None
            audit_id = self._change_audit(actor, action, "applied", dto, fields=[f"image.{image_type}"],
                                          detail=detail, request_id=request_id, change_request_id=cr_id,
                                          artwork_blob=blob, reverts=reverts)
        return {"status": "applied", "auditId": audit_id, "images": self._images(item_id)}

    def delete_image(self, p: Principal, item_id, image_type, index, reason="", request_id=None):
        self.require(p, "editor", request_id)
        item = self.access(p, item_id, request_id)
        self._check_image_type(image_type, index)
        present = [i for i in self._images(item_id) if i["type"] == image_type
                   and (index is None or i["index"] == index)]
        if not present:
            raise AppError(404, "not_found", "This image does not exist.")
        self._budget(self.write_budget, p, "changes")
        payload = {"image_type": image_type, "index": index}
        if self._needs_review(p, "image_delete"):
            summary = [{"field": "image", "label": f"{image_type} image", "from": "present", "to": "deleted"}]
            return self._queue(p, item, "image_delete", payload, summary, reason)
        return self._do_image_delete(self._actor(p), item_id, payload, request_id=request_id)

    def _do_image_delete(self, actor, item_id, payload, *, request_id=None, cr_id=None, approved_by=None):
        dto = self._admin_item(item_id, actor.view_user_id)
        image_type, index = payload["image_type"], payload.get("index")
        self._check_image_type(image_type, index)
        with self._lock(item_id):
            blob = self._backup_image(item_id, image_type, index if image_type == "Backdrop" else None)
            detail = {"image_type": image_type, "index": index, **({"approvedBy": approved_by} if approved_by else {})}
            try:
                self.jf.admin_delete_image(item_id, image_type, index)
            except JellyfinError as exc:
                self._change_audit(actor, "image_delete", "failed", dto, fields=[f"image.{image_type}"],
                                   detail={**detail, "status": exc.status}, request_id=request_id, change_request_id=cr_id)
                raise AppError(502, "jellyfin_rejected", "Jellyfin did not delete the image.") from None
            audit_id = self._change_audit(actor, "image_delete", "applied", dto, fields=[f"image.{image_type}"],
                                          detail=detail, request_id=request_id, change_request_id=cr_id,
                                          artwork_blob=blob)
        return {"status": "applied", "auditId": audit_id, "images": self._images(item_id)}

    # -------------------------------------------------------------- history
    def _history_row(self, row, reverted):
        detail = json.loads(row["detail"]) if row.get("detail") else None
        revertible = (row["outcome"] in ("applied", "applied_with_differences", "queued") and row["id"] not in reverted
                      and ((row["action"] in ("update", "revert") and row.get("before"))
                           or (row["action"] in ("identify", "refresh", "refresh_bulk") and row.get("before"))
                           or (row["action"].startswith("image_") and row.get("artwork_blob"))))
        return {"id": row["id"], "ts": row["ts"], "action": row["action"], "outcome": row["outcome"],
                "user": row["username"], "itemId": row["item_id"], "itemName": row["item_name"],
                "itemType": row["item_type"], "fields": row["fields"],
                "before": row["before"] if row["action"] in ("update", "revert") else None,
                "after": row["after"], "detail": detail, "reverts": row["reverts"],
                "reverted": row["id"] in reverted, "revertible": bool(revertible),
                "requestId": row["change_request_id"]}

    def item_history(self, p: Principal, item_id):
        self.access(p, item_id)
        rows = self.store.item_history(item_id)
        reverted = self.store.reverted_ids([r["id"] for r in rows])
        return {"history": [self._history_row(r, reverted) for r in rows]}

    def recent(self, p: Principal, before_id=None):
        rows = self.store.recent(user_id=None if p.role == "reviewer" else p.user_id, limit=50,
                                 before_id=before_id)
        reverted = self.store.reverted_ids([r["id"] for r in rows])
        visible = []
        for r in rows:
            if r["item_id"] and self._safe_access(p, r["item_id"]):
                visible.append(self._history_row(r, reverted))
        return {"history": visible}

    def revert(self, p: Principal, audit_id, confirm=False, reason="", request_id=None):
        self.require(p, "editor", request_id)
        row = self.store.audit_entry(audit_id) if isinstance(audit_id, int) else None
        if not row or row["category"] != "change" or not row["item_id"]:
            raise AppError(404, "not_found", "History entry not found.")
        item = self.access(p, row["item_id"], request_id)
        if audit_id in self.store.reverted_ids([audit_id]):
            raise AppError(409, "already_reverted", "This change has already been reverted.")
        if row["outcome"] not in ("applied", "applied_with_differences", "queued"):
            raise AppError(400, "invalid", "Only successful changes can be reverted.")
        action = row["action"]
        if action in ("update", "revert"):
            if not row["before"] or not row["after"]:
                raise AppError(400, "invalid", "This change cannot be reverted.")
            payload = {"kind": "fields", "audit_id": audit_id,
                       "changes": {f: {"from": row["after"].get(f), "to": row["before"][f]} for f in row["before"]}}
        elif action in ("identify", "refresh", "refresh_bulk"):
            if not row["before"]:
                raise AppError(400, "invalid", "This change cannot be reverted.")
            if confirm is not True:
                raise AppError(428, "confirmation_required",
                               "Restoring the earlier values overwrites the current metadata of these fields.")
            payload = {"kind": "fields_force", "audit_id": audit_id,
                       "changes": {f: {"to": v} for f, v in row["before"].items()}}
        elif action.startswith("image_") and row.get("artwork_blob"):
            detail = json.loads(row["detail"] or "{}")
            image_type = detail.get("image_type") or detail.get("type")
            index = detail.get("index") if image_type == "Backdrop" else None
            if action == "image_delete" and image_type == "Backdrop":
                index = None  # a deleted backdrop is restored as an additional backdrop
            payload = {"kind": "image", "audit_id": audit_id, "image_type": image_type, "index": index,
                       "blob": row["artwork_blob"]}
        else:
            raise AppError(400, "invalid", "This change cannot be reverted.")
        self._budget(self.write_budget, p, "changes")
        if self._needs_review(p, "revert"):
            summary = [{"field": "revert", "label": "Revert", "from": None,
                        "to": f"Undo change #{audit_id} ({action})"}]
            return self._queue(p, item, "revert", payload, summary, reason)
        return self._do_revert(self._actor(p), row["item_id"], payload, request_id=request_id)

    def _do_revert(self, actor, item_id, payload, *, request_id=None, cr_id=None, approved_by=None):
        kind, audit_id = payload["kind"], payload["audit_id"]
        if audit_id in self.store.reverted_ids([audit_id]):
            raise AppError(409, "already_reverted", "This change has already been reverted.")
        if kind in ("fields", "fields_force"):
            return self._do_update(actor, item_id, {"changes": payload["changes"]}, request_id=request_id,
                                   cr_id=cr_id, reverts=audit_id, force=kind == "fields_force", action="revert",
                                   approved_by=approved_by)
        data = self.store.load_blob(payload["blob"])
        if data is None:
            raise AppError(410, "gone", "The previous image is no longer stored.")
        try:
            info, cleaned = IMG.validate(data, IMG.MIME[IMG.sniff(data)], max_bytes=50 * 1024 * 1024,
                                         min_side=1, strip=False)
        except IMG.ImageError:
            raise AppError(410, "gone", "The previous image cannot be restored.") from None
        return self._do_image_upload(actor, item_id, {"image_type": payload["image_type"], "index": payload["index"],
                                                      "mime": info.mime, "width": info.width,
                                                      "height": info.height, "bytes": len(cleaned)},
                                     cleaned, request_id=request_id, cr_id=cr_id, approved_by=approved_by,
                                     reverts=audit_id, action="revert")

    # ------------------------------------------------------ review workflow
    def _queue(self, p: Principal, item, operation, payload, summary, reason, blob=None):
        reason = self._clean_text(reason, 500, "Reason") or ""
        rid = self.store.create_request(requester_id=p.user_id, requester_name=p.username, item_id=item["Id"],
                                        item_name=self._display_name(item), item_type=item.get("Type"),
                                        operation=operation, payload=payload, summary=summary, reason=reason,
                                        blob=blob)
        self._change_audit(self._actor(p), operation, "pending_review", item, detail={"changeRequest": rid},
                           change_request_id=rid)
        return {"status": "pending_review", "requestId": rid}

    def list_requests(self, p: Principal, status="pending"):
        if status not in ("pending", "applied", "rejected", "failed", "conflict"):
            raise AppError(400, "invalid", "Invalid status.")
        rows = self.store.list_requests(status, None if p.role == "reviewer" else p.user_id)
        out = []
        for r in rows:
            if not self._safe_access(p, r["item_id"]):
                continue
            out.append({"id": r["id"], "created": r["created_at"], "status": r["status"],
                        "requester": r["requester_name"], "mine": r["requester_id"] == p.user_id,
                        "itemId": r["item_id"], "itemName": r["item_name"], "itemType": r["item_type"],
                        "operation": r["operation"], "summary": r["summary"], "reason": r["reason"],
                        "reviewer": r["reviewer_name"], "reviewed": r["reviewed_at"], "result": r["result"]})
        return {"requests": out}

    def decide_request(self, p: Principal, request_id_value, approve: bool, note="", request_id=None):
        req = self.store.get_request(request_id_value) if isinstance(request_id_value, int) else None
        if not req:
            raise AppError(404, "not_found", "Change request not found.")
        own = req["requester_id"] == p.user_id
        if approve or not own:
            self.require(p, "reviewer", request_id)
        note = self._clean_text(note, 500, "Note") or ""
        item = self.access(p, req["item_id"], request_id)
        if approve and own:
            self.security("self_approval_denied", session=p.session, item_id=req["item_id"], request_id=request_id)
            raise AppError(403, "forbidden", "You cannot approve your own change.")
        if not approve:
            if not self.store.claim_request(req["id"], p.user_id, p.username, "rejected", note):
                raise AppError(409, "conflict", "This request was already decided.")
            self._change_audit(self._actor(p), req["operation"], "rejected", item,
                               detail={"changeRequest": req["id"], "note": note}, change_request_id=req["id"])
            return {"status": "rejected"}
        requester = self.store.get_grant(req["requester_id"])
        if requester is None or requester["role"] == "viewer":
            self.store.claim_request(req["id"], p.user_id, p.username, "rejected", "requester no longer authorized")
            raise AppError(409, "conflict", "The requester is no longer authorized; the request was closed.")
        if not self.store.claim_request(req["id"], p.user_id, p.username, "applied", note):
            raise AppError(409, "conflict", "This request was already decided.")
        actor = Actor(req["requester_id"], req["requester_name"], None, p.user_id)
        payload, op = req["payload"], req["operation"]
        try:
            if op == "update":
                result = self._do_update(actor, req["item_id"], payload, request_id=request_id, cr_id=req["id"],
                                         approved_by=p.username)
            elif op in ("refresh", "refresh_bulk"):
                result = self._do_refresh(actor, req["item_id"], payload, request_id=request_id, cr_id=req["id"],
                                          user_key=p.user_id, approved_by=p.username)
            elif op == "identify":
                result = self._do_identify(actor, req["item_id"], payload, request_id=request_id, cr_id=req["id"],
                                           approved_by=p.username)
            elif op == "image_remote":
                result = self._do_image_remote(actor, req["item_id"], payload, request_id=request_id,
                                               cr_id=req["id"], approved_by=p.username)
            elif op == "image_upload":
                data = self.store.load_blob(req["blob"])
                if data is None or hashlib.sha256(data).hexdigest() != payload.get("sha256"):
                    raise AppError(410, "gone", "The uploaded image is no longer available.")
                result = self._do_image_upload(actor, req["item_id"], payload, data, request_id=request_id,
                                               cr_id=req["id"], approved_by=p.username)
            elif op == "image_delete":
                result = self._do_image_delete(actor, req["item_id"], payload, request_id=request_id,
                                               cr_id=req["id"], approved_by=p.username)
            elif op == "revert":
                result = self._do_revert(actor, req["item_id"], payload, request_id=request_id,
                                         cr_id=req["id"], approved_by=p.username)
            else:
                raise AppError(400, "invalid", "Unknown operation.")
        except AppError as exc:
            self.store.finish_request(req["id"], "conflict" if exc.status == 409 else "failed", exc.message)
            raise
        return {**result, "requestId": req["id"]}

    # ---------------------------------------------------------- maintenance
    def maintenance(self):
        for s in self.sessions.sweep():
            self.jf.logout(s.token, s.device_id)
        return self.store.purge(change_days=self.cfg.audit_retention_days,
                                security_days=self.cfg.security_retention_days,
                                artwork_max_bytes=self.cfg.artwork_history_max_bytes)
