"""In-memory rate limiting (single process; state resets on restart by design)."""
from __future__ import annotations

import threading
import time
from collections import deque


class SlidingWindow:
    """Allow at most `limit` events per `window` seconds for each key."""

    def __init__(self, limit: int, window: float, max_keys: int = 10000):
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self._events: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _trim(self, q, now):
        while q and q[0] <= now - self.window:
            q.popleft()

    def hit(self, key: str) -> float:
        """Record an event. Returns 0 if allowed, else seconds until retry."""
        now = time.monotonic()
        with self._lock:
            q = self._events.get(key)
            if q is None:
                if len(self._events) >= self.max_keys:
                    self._gc(now)
                q = self._events[key] = deque()
            self._trim(q, now)
            if len(q) >= self.limit:
                return max(1.0, q[0] + self.window - now)
            q.append(now)
            return 0.0

    def count(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            q = self._events.get(key)
            if not q:
                return 0
            self._trim(q, now)
            return len(q)

    def blocked_for(self, key: str) -> float:
        now = time.monotonic()
        with self._lock:
            q = self._events.get(key)
            if not q:
                return 0.0
            self._trim(q, now)
            return max(1.0, q[0] + self.window - now) if len(q) >= self.limit else 0.0

    def reset(self, key: str):
        with self._lock:
            self._events.pop(key, None)

    def _gc(self, now):
        for k in [k for k, q in self._events.items() if not q or q[-1] <= now - self.window]:
            del self._events[k]
        if len(self._events) >= self.max_keys:  # still full: drop oldest keys
            for k in sorted(self._events, key=lambda k: self._events[k][-1])[: self.max_keys // 10]:
                del self._events[k]
