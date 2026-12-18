"""Distributed Redis-backed locks with safe in-process fallback for single-owner safety."""

from __future__ import annotations

import contextlib
import threading
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from app.database.redis_client import get_redis, invalidate_redis

_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

_RENEW_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], tonumber(ARGV[2]))
else
    return 0
end
"""

_LOCAL_THREAD_LOCK = threading.Lock()
_LOCAL_LEASES: dict[str, tuple[str, float]] = {}


def _local_try_acquire(key: str, owner: str, ttl_seconds: int) -> bool:
    now = time.monotonic()
    with _LOCAL_THREAD_LOCK:
        cur = _LOCAL_LEASES.get(key)
        if cur is not None:
            cur_owner, exp = cur
            if exp > now and cur_owner != owner:
                return False
        _LOCAL_LEASES[key] = (owner, now + max(1, ttl_seconds))
        return True


def _local_renew(key: str, owner: str, ttl_seconds: int) -> bool:
    now = time.monotonic()
    with _LOCAL_THREAD_LOCK:
        cur = _LOCAL_LEASES.get(key)
        if cur is None or cur[0] != owner or cur[1] <= now:
            return False
        _LOCAL_LEASES[key] = (owner, now + max(1, ttl_seconds))
        return True


def _local_release(key: str, owner: str) -> None:
    with _LOCAL_THREAD_LOCK:
        cur = _LOCAL_LEASES.get(key)
        if cur is not None and cur[0] == owner:
            _LOCAL_LEASES.pop(key, None)


def clear_local_locks() -> None:
    """Test helper to reset process-local lock leases."""
    with _LOCAL_THREAD_LOCK:
        _LOCAL_LEASES.clear()


async def try_acquire_lease(key: str, owner: str, ttl_seconds: int = 30) -> bool:
    """Acquire an exclusive short-lived lease in Redis (with process-local fallback)."""
    redis = await get_redis()
    if redis is not None:
        try:
            ok = await redis.set(key, owner, nx=True, ex=max(1, ttl_seconds))
            return bool(ok)
        except Exception:
            invalidate_redis()
    return _local_try_acquire(key, owner, ttl_seconds)


async def renew_lease(key: str, owner: str, ttl_seconds: int = 30) -> bool:
    redis = await get_redis()
    if redis is not None:
        try:
            res = await redis.eval(_RENEW_LUA, 1, key, owner, str(max(1, ttl_seconds)))
            return bool(res)
        except Exception:
            invalidate_redis()
    return _local_renew(key, owner, ttl_seconds)


async def release_lease(key: str, owner: str) -> None:
    redis = await get_redis()
    if redis is not None:
        try:
            await redis.eval(_RELEASE_LUA, 1, key, owner)
            return
        except Exception:
            invalidate_redis()
    _local_release(key, owner)


async def is_lease_active(key: str) -> bool:
    redis = await get_redis()
    if redis is not None:
        try:
            val = await redis.get(key)
            return val is not None
        except Exception:
            invalidate_redis()
    now = time.monotonic()
    with _LOCAL_THREAD_LOCK:
        cur = _LOCAL_LEASES.get(key)
        return bool(cur is not None and cur[1] > now)


@asynccontextmanager
async def acquire_position_lock(
    user_id: uuid.UUID | str,
    position_id: uuid.UUID | str,
    *,
    ttl_seconds: int = 30,
) -> AsyncIterator[bool]:
    """Non-blocking exclusive per-(user, position) lock preventing concurrent exit races."""
    key = f"lock:pos:{user_id}:{position_id}"
    owner = uuid.uuid4().hex
    acquired = await try_acquire_lease(key, owner, ttl_seconds=ttl_seconds)
    try:
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(Exception):
                await release_lease(key, owner)


async def mark_worker_monitor_active(owner: str, ttl_seconds: int = 30) -> None:
    """Publish external Celery worker monitor heartbeat so in-process loops stand down."""
    redis: Any | None = await get_redis()
    key = "monitor:worker:active"
    if redis is not None:
        try:
            await redis.set(key, owner, ex=max(5, ttl_seconds))
            return
        except Exception:
            invalidate_redis()
    with _LOCAL_THREAD_LOCK:
        _LOCAL_LEASES[key] = (owner, time.monotonic() + max(5, ttl_seconds))


async def is_worker_monitor_active() -> bool:
    return await is_lease_active("monitor:worker:active")
