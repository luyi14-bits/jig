"""Bounded, thread-safe storage for exact response cache keys."""

from __future__ import annotations

from collections import OrderedDict
from threading import Lock
from time import monotonic


class ResponseCache:
    def __init__(self, ttl_seconds: int = 300, max_entries: int = 256) -> None:
        if ttl_seconds < 0 or max_entries < 1:
            raise ValueError("Invalid cache limits")
        self._cache: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._ttl = ttl_seconds
        self._limit = max_entries
        self._lock = Lock()

    def get(self, prompt: str) -> str | None:
        with self._lock:
            entry = self._cache.get(prompt)
            if entry is None:
                return None
            if monotonic() >= entry[0]:
                del self._cache[prompt]
                return None
            self._cache.move_to_end(prompt)
            return entry[1]

    def set(self, prompt: str, result: str) -> None:
        with self._lock:
            self._cache[prompt] = (monotonic() + self._ttl, result)
            self._cache.move_to_end(prompt)
            while len(self._cache) > self._limit:
                self._cache.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
