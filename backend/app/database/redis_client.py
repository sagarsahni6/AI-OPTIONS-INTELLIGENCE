from __future__ import annotations

import time

import redis.asyncio as aioredis

from app.core.config import get_settings

_redis_client: aioredis.Redis | None = None
_last_failed_probe: float = 0.0
_last_healthy_ping: float = 0.0
_PROBE_COOLDOWN_SECONDS = 15.0
_PING_INTERVAL_SECONDS = 10.0


async def get_redis() -> aioredis.Redis | None:
    """Return shared async Redis client with liveness check and graceful reconnect on drop."""
    global _redis_client, _last_failed_probe, _last_healthy_ping

    settings = get_settings()
    if settings.environment == "test" and settings.redis_url == "redis://localhost:6379/0":
        return None

    now = time.monotonic()
    if _redis_client is not None:
        if now - _last_healthy_ping < _PING_INTERVAL_SECONDS:
            return _redis_client
        try:
            await _redis_client.ping()
            _last_healthy_ping = now
            return _redis_client
        except Exception:
            await close_redis()
            _last_failed_probe = now
            return None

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
        _last_healthy_ping = now
        return _redis_client
    except Exception:
        _last_failed_probe = time.monotonic()
        await client.aclose()
        return None


def invalidate_redis() -> None:
    """Reset cached Redis handle after a downstream transport failure."""
    global _redis_client, _last_failed_probe
    _redis_client = None
    _last_failed_probe = time.monotonic()


async def close_redis() -> None:
    global _redis_client, _last_healthy_ping
    if _redis_client is not None:
        try:
            await _redis_client.aclose()
        except Exception:
            pass
        _redis_client = None
        _last_healthy_ping = 0.0
