from __future__ import annotations

import json
import time
from typing import Any

from app.database.redis_client import get_redis, invalidate_redis


class SharedTTLCache:
    """Redis-backed TTL cache with automatic local in-memory fallback when Redis is unavailable."""

    def __init__(self, max_local_entries: int = 4096) -> None:
        self._max_local = max_local_entries
        self._local: dict[str, tuple[float, str]] = {}

    async def get_json(self, key: str) -> Any | None:
        redis = await get_redis()
        if redis is not None:
            try:
                raw = await redis.get(key)
                if raw is not None:
                    return json.loads(raw)
            except Exception:
                invalidate_redis()

        entry = self._local.get(key)
        if entry is None:
            return None
        exp_mono, raw_local = entry
        if time.monotonic() > exp_mono:
            self._local.pop(key, None)
            return None
        try:
            return json.loads(raw_local)
        except ValueError:
            return None

    async def set_json(self, key: str, value: Any, ttl_seconds: int) -> None:
        ttl = max(1, int(ttl_seconds))
        raw = json.dumps(value, default=str, separators=(",", ":"))
        if len(self._local) >= self._max_local:
            # Evict expired entries first, then oldest
            now = time.monotonic()
            expired = [k for k, (exp, _) in self._local.items() if exp <= now]
            for k in expired:
                self._local.pop(k, None)
            if len(self._local) >= self._max_local:
                oldest = next(iter(self._local))
                self._local.pop(oldest, None)
        self._local[key] = (time.monotonic() + ttl, raw)

        redis = await get_redis()
        if redis is not None:
            try:
                await redis.set(key, raw, ex=ttl)
            except Exception:
                invalidate_redis()

    async def delete(self, key: str) -> None:
        self._local.pop(key, None)
        redis = await get_redis()
        if redis is not None:
            try:
                await redis.delete(key)
            except Exception:
                invalidate_redis()


shared_cache = SharedTTLCache()
