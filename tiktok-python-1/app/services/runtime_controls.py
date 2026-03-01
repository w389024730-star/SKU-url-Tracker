from __future__ import annotations

import copy
import math
import time
from collections import defaultdict, deque
from threading import Lock
from typing import Any


class TTLCache:
    def __init__(self, ttl_seconds: int = 600, max_entries: int = 500) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = Lock()

    def _prune_expired(self) -> None:
        now = time.time()
        expired_keys = [key for key, (expires_at, _) in self._store.items() if expires_at <= now]
        for key in expired_keys:
            self._store.pop(key, None)

    def _prune_overflow(self) -> None:
        if len(self._store) <= self.max_entries:
            return
        # Drop oldest-expiring entries first.
        to_remove = sorted(self._store.items(), key=lambda kv: kv[1][0])[: len(self._store) - self.max_entries]
        for key, _ in to_remove:
            self._store.pop(key, None)

    def get(self, key: str) -> Any | None:
        with self._lock:
            self._prune_expired()
            item = self._store.get(key)
            if not item:
                return None
            _, value = item
            return copy.deepcopy(value)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            expires_at = time.time() + self.ttl_seconds
            self._store[key] = (expires_at, copy.deepcopy(value))
            self._prune_expired()
            self._prune_overflow()

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


class SlidingWindowRateLimiter:
    def __init__(self, max_requests: int = 30, window_seconds: int = 60) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def allow(self, key: str, tokens: int = 1) -> tuple[bool, int, int]:
        if tokens <= 0:
            return True, 0, self.max_requests

        now = time.monotonic()
        with self._lock:
            events = self._events[key]
            cutoff = now - self.window_seconds
            while events and events[0] <= cutoff:
                events.popleft()

            used = len(events)
            if used + tokens > self.max_requests:
                retry_after = self.window_seconds
                if events:
                    retry_after = max(1, math.ceil(self.window_seconds - (now - events[0])))
                remaining = max(0, self.max_requests - used)
                return False, retry_after, remaining

            for _ in range(tokens):
                events.append(now)

            remaining = max(0, self.max_requests - len(events))
            return True, 0, remaining
