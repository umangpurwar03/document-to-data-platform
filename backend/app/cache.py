"""In-memory LRU response cache with TTL.

Repeated extraction of the same document + schema is served from cache,
mirroring the response caching used to harden production LLM pipelines:
fewer model calls, lower latency, lower cost. Keys are content hashes,
so no document text is retained as a key.
"""
from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from typing import Any


def cache_key(schema_signature: str, payload: str | bytes, mode: str) -> str:
    """Content-addressed key: schema signature + document/file hash + mode."""
    data = payload if isinstance(payload, bytes) else payload.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    return f"{mode}:{schema_signature}:{digest}"


class TTLCache:
    def __init__(self, max_entries: int = 256, ttl_seconds: float = 3600.0):
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._store: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Any | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self.misses += 1
                return None
            expires_at, value = entry
            if now > expires_at:
                del self._store[key]
                self.misses += 1
                return None
            self._store.move_to_end(key)  # LRU refresh
            self.hits += 1
            return value

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._store[key] = (time.monotonic() + self.ttl_seconds, value)
            self._store.move_to_end(key)
            while len(self._store) > self.max_entries:
                self._store.popitem(last=False)  # evict least recently used

    def stats(self) -> dict:
        with self._lock:
            return {
                "entries": len(self._store),
                "max_entries": self.max_entries,
                "ttl_seconds": self.ttl_seconds,
                "hits": self.hits,
                "misses": self.misses,
            }
