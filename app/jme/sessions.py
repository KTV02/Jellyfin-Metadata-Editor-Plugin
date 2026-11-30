"""Server-side, in-memory sessions.

The cookie carries a random 256-bit value; only its SHA-256 is kept as the
lookup key. Sessions (and the per-user Jellyfin token they hold) live only in
process memory, so a restart signs everyone out and nothing token-bearing is
written to disk or backups.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass, field

COOKIE = "__Host-jme"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass
class Session:
    key: str
    user_id: str
    username: str
    token: str
    device_id: str
    csrf: str
    tailscale_login: str | None
    created: float
    last_seen: float
    last_validated: float
    is_jellyfin_admin: bool = False
    access: dict = field(default_factory=dict)       # item_id -> (expiry, dto, ancestor ids)
    candidates: dict = field(default_factory=dict)   # cid -> (item_id, search result, 'search' | 'imdb')
    images: dict = field(default_factory=dict)       # cid -> (item_id, type, url, provider)

    def remember(self, mapping: dict, key, value, limit=200):
        if len(mapping) >= limit:
            for old in list(mapping)[: limit // 4]:
                del mapping[old]
        mapping[key] = value


class SessionStore:
    def __init__(self, idle: int, absolute: int, per_user: int = 5, total: int = 500):
        self.idle, self.absolute, self.per_user, self.total = idle, absolute, per_user, total
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self, *, user_id, username, token, device_id, tailscale_login, is_admin=False):
        raw = secrets.token_urlsafe(32)
        now = time.monotonic()
        s = Session(key=_hash(raw), user_id=user_id, username=username, token=token,
                    device_id=device_id, csrf=secrets.token_urlsafe(32), tailscale_login=tailscale_login,
                    created=now, last_seen=now, last_validated=now, is_jellyfin_admin=is_admin)
        evicted = []
        with self._lock:
            # The same Jellyfin device id is reused, so an older session of this
            # user on the same identity has already lost its Jellyfin token.
            for k, old in list(self._sessions.items()):
                if old.user_id == user_id and old.device_id == device_id:
                    evicted.append(self._sessions.pop(k))
            mine = sorted((x for x in self._sessions.values() if x.user_id == user_id), key=lambda x: x.created)
            while len(mine) >= self.per_user:
                evicted.append(self._sessions.pop(mine.pop(0).key))
            if len(self._sessions) >= self.total:
                oldest = min(self._sessions.values(), key=lambda x: x.last_seen)
                evicted.append(self._sessions.pop(oldest.key))
            self._sessions[s.key] = s
        return raw, s, evicted

    def get(self, raw: str | None):
        if not raw or len(raw) > 100:
            return None
        key = _hash(raw)
        now = time.monotonic()
        with self._lock:
            s = self._sessions.get(key)
            if s is None:
                return None
            if now - s.last_seen > self.idle or now - s.created > self.absolute:
                del self._sessions[key]
                return None
            s.last_seen = now
            return s

    def destroy(self, s: Session):
        with self._lock:
            return self._sessions.pop(s.key, None)

    def destroy_user(self, user_id: str):
        with self._lock:
            gone = [k for k, s in self._sessions.items() if s.user_id == user_id]
            return [self._sessions.pop(k) for k in gone]

    def sweep(self):
        now = time.monotonic()
        with self._lock:
            gone = [k for k, s in self._sessions.items()
                    if now - s.last_seen > self.idle or now - s.created > self.absolute]
            return [self._sessions.pop(k) for k in gone]

    def all(self):
        with self._lock:
            return list(self._sessions.values())

    def count(self):
        with self._lock:
            return len(self._sessions)
