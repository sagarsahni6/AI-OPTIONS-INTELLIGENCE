from __future__ import annotations

import time

import redis.asyncio as aioredis

from app.core.config import get_settings

_redis_client: aioredis.Redis | None = None
_last_failed_probe: float = 0.0
_PROBE_COOLDOWN_SECONDS = 15.0


async def get_redis() -> aioredis.Redis | None:
    """Return shared async Redis client or None if unreachable in dev/test."""
    global _redis_client, _last_failed_probe
    if _redis_client is not None:
        return _redis_client

    settings = get_settings()
    if settings.environment == "test" and settings.redis_url == "redis://localhost:6379/0":
        return None

    now = time.monotonic()
    if now - _last_failed_probe < _PROBE_COOLDOWN_SECONDS:
        return None

    client = aioredis.from_url(
        settings.redis_url,
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
    )
    try:
        await client.ping()
        _redis_client = client
        return _redis_client
    except Exception:
        _last_failed_probe = time.monotonic()
        await client.aclose()
        return None


async def close_redis() -> None:
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None
