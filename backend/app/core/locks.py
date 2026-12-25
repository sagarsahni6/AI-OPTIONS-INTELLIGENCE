"""Distributed Redis-backed locks with safe in-process fallback for single-owner safety."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session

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

# Acquire-or-refresh: the current owner re-acquiring extends its own lease
# instead of failing against itself (loop leases with TTL > sleep interval
# otherwise self-block and halve cadence). A different owner still fails.
_ACQUIRE_LUA = """
local cur = redis.call("get", KEYS[1])
if cur == ARGV[1] then
    return redis.call("expire", KEYS[1], tonumber(ARGV[2]))
end
if cur then
    return 0
end
redis.call("set", KEYS[1], ARGV[1], "EX", tonumber(ARGV[2]))
return 1
"""

_LOCAL_THREAD_LOCK = threading.Lock()
_LOCAL_LEASES: dict[str, tuple[str, float]] = {}
_SQLITE_WRITE_LOCKS: dict[int, asyncio.Lock] = {}
_HELD_SQLITE_LOCK_LOOPS: contextvars.ContextVar[frozenset[int]] = contextvars.ContextVar(
    "_held_sqlite_lock_loops", default=frozenset()
)


@asynccontextmanager
async def acquire_sqlite_write_lock(db: Any | None = None) -> AsyncIterator[None]:
    """Serialize SQLite write transactions per event loop (re-entrant per asyncio task)."""
    bind = getattr(db, "bind", None)
    dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
    if dialect_name is not None and dialect_name != "sqlite":
        yield
        return
    loop_id = id(asyncio.get_running_loop())
    held = _HELD_SQLITE_LOCK_LOOPS.get()
    if loop_id in held:
        yield
        return
    lock = _SQLITE_WRITE_LOCKS.get(loop_id)
    if lock is None:
        lock = asyncio.Lock()
        _SQLITE_WRITE_LOCKS[loop_id] = lock
    async with lock:
        token = _HELD_SQLITE_LOCK_LOOPS.set(held | {loop_id})
        try:
            yield
        finally:
            _HELD_SQLITE_LOCK_LOOPS.reset(token)


@event.listens_for(Session, "after_flush")
def _mark_session_uncommitted_write(session: Session, _flush_context: Any) -> None:
    session.info["_has_uncommitted_write"] = True


@event.listens_for(Session, "do_orm_execute")
def _mark_session_uncommitted_write_dml(orm_execute_state: Any) -> None:
    stmt = orm_execute_state.statement
    is_dml = bool(
        orm_execute_state.is_insert
        or orm_execute_state.is_update
        or orm_execute_state.is_delete
        or getattr(stmt, "is_dml", False)
    )
    if not is_dml and hasattr(stmt, "text"):
        prefix = str(stmt.text).lstrip()[:12].upper()
        is_dml = prefix.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
    if is_dml:
        orm_execute_state.session.info["_has_uncommitted_write"] = True


@event.listens_for(Session, "after_commit")
def _clear_session_uncommitted_write_on_commit(session: Session) -> None:
    if not session.in_transaction():
        session.info.pop("_has_uncommitted_write", None)


@event.listens_for(Session, "after_rollback")
def _clear_session_uncommitted_write_on_rollback(session: Session) -> None:
    if not session.in_transaction():
        session.info.pop("_has_uncommitted_write", None)


def _can_isolate_best_effort_write(db: Any) -> AsyncEngine | None:
    bind = getattr(db, "bind", None)
    if not isinstance(bind, AsyncEngine):
        return None
    if ":memory:" in str(bind.url):
        return None
    if getattr(db, "new", None) or getattr(db, "dirty", None) or getattr(db, "deleted", None):
        return None
    info = getattr(db, "info", None)
    if isinstance(info, dict) and info.get("_has_uncommitted_write"):
        return None
    return bind


async def run_best_effort_sqlite_write(
    db: Any,
    write_fn: Callable[[Any], Awaitable[bool | None]],
    *,
    acquire_lock: bool = True,
) -> bool:
    """Persist best-effort telemetry/cache rows without rolling back caller's session.

    When ``db`` is backed by a file/network ``AsyncEngine`` and holds no
    uncommitted ORM writes, executes ``write_fn`` inside an isolated short-lived
    ``AsyncSession`` so lock contention or constraint conflicts can never call
    ``db.rollback()`` or expire ORM objects on the caller's session. Otherwise
    falls back to a SQL ``SAVEPOINT`` (or direct session when mocked).
    """
    isolated_engine = _can_isolate_best_effort_write(db)
    if isolated_engine is not None:
        from app.database import session as db_session_mod

        using_telemetry_engine = False
        target_engine = isolated_engine
        if isolated_engine is db_session_mod._engine:
            tel_engine = db_session_mod.get_telemetry_engine()
            if tel_engine is not None:
                target_engine = tel_engine
                using_telemetry_engine = True

        if using_telemetry_engine:
            # Dedicated telemetry pool is disjoint from HTTP request QueuePool:
            # check out connection BEFORE acquiring _SQLITE_WRITE_LOCKS so pool
            # saturation can never deadlock the process-wide write lock.
            try:
                async with target_engine.connect() as conn:
                    async with acquire_sqlite_write_lock(target_engine) if acquire_lock else contextlib.nullcontext():
                        async with AsyncSession(bind=conn, expire_on_commit=False, autoflush=False) as wdb:
                            try:
                                should_commit = await write_fn(wdb)
                                if should_commit is not False:
                                    await wdb.commit()
                                    await conn.commit()
                                return True
                            except Exception:
                                with contextlib.suppress(Exception):
                                    await wdb.rollback()
                                with contextlib.suppress(Exception):
                                    await conn.rollback()
                                return False
            except Exception:
                return False

        async with acquire_sqlite_write_lock(target_engine) if acquire_lock else contextlib.nullcontext():
            async with AsyncSession(bind=target_engine, expire_on_commit=False, autoflush=False) as wdb:
                is_sqlite = target_engine.dialect.name == "sqlite"
                if is_sqlite:
                    with contextlib.suppress(Exception):
                        await wdb.execute(text("PRAGMA busy_timeout=2000"))
                try:
                    should_commit = await write_fn(wdb)
                    if should_commit is not False:
                        await wdb.commit()
                    return True
                except Exception:
                    with contextlib.suppress(Exception):
                        await wdb.rollback()
                    return False
                finally:
                    if is_sqlite:
                        with contextlib.suppress(Exception):
                            await wdb.execute(text("PRAGMA busy_timeout=30000"))

    begin_nested = getattr(db, "begin_nested", None)
    if callable(begin_nested):
        async with acquire_sqlite_write_lock(db) if acquire_lock else contextlib.nullcontext():
            try:
                async with begin_nested():
                    await write_fn(db)
                return True
            except Exception:
                return False

    try:
        should_commit = await write_fn(db)
        if should_commit is not False:
            await db.commit()
        return True
    except Exception:
        with contextlib.suppress(Exception):
            await db.rollback()
        return False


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


def _redis_expected() -> bool:
    """True when a real Redis is configured (not the test-env stub)."""
    from app.core.config import get_settings

    settings = get_settings()
    return settings.environment != "test" and bool((settings.redis_url or "").strip())


async def try_acquire_lease(key: str, owner: str, ttl_seconds: int = 30, *, fail_closed: bool = False) -> bool:
    """Acquire an exclusive short-lived lease in Redis (with process-local fallback).

    Re-acquiring with the same owner refreshes the lease (matching the
    process-local fallback); a different owner is refused while held.

    M-21: with ``fail_closed=True`` (LIVE position locks), a configured but
    unreachable Redis refuses the lease instead of silently degrading to a
    process-local lock that other processes cannot see.
    """
    redis = await get_redis()
    if redis is not None:
        try:
            ok = await redis.eval(_ACQUIRE_LUA, 1, key, owner, str(max(1, ttl_seconds)))
            return bool(ok)
        except Exception:
            invalidate_redis()
            if fail_closed:
                return False
    elif fail_closed and _redis_expected():
        return False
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
    from app.core.config import TradingMode, get_settings

    key = f"lock:pos:{user_id}:{position_id}"
    owner = uuid.uuid4().hex
    # M-21: in LIVE mode, exit exclusivity must not silently degrade to a
    # process-local lock when Redis is configured but down.
    fail_closed = get_settings().trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED
    acquired = await try_acquire_lease(key, owner, ttl_seconds=ttl_seconds, fail_closed=fail_closed)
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


async def mark_delivery_worker_active(owner: str, ttl_seconds: int = 120) -> None:
    """H-20: heartbeat for the Celery CNC delivery monitor."""
    redis: Any | None = await get_redis()
    key = "monitor:delivery-worker:active"
    if redis is not None:
        try:
            await redis.set(key, owner, ex=max(5, ttl_seconds))
            return
        except Exception:
            invalidate_redis()
    with _LOCAL_THREAD_LOCK:
        _LOCAL_LEASES[key] = (owner, time.monotonic() + max(5, ttl_seconds))


async def is_delivery_worker_active() -> bool:
    return await is_lease_active("monitor:delivery-worker:active")
