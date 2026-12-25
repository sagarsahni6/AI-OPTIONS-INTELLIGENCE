"""Shared Redis-backed token buckets and exchange OPS monitoring with process-local fallback."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from typing import Any

from app.core.exceptions import BrokerError
from app.core.logging import get_logger
from app.database.redis_client import get_redis, invalidate_redis
from app.monitoring.metrics import (
    broker_exchange_ops_current,
    broker_exchange_ops_ratio,
    broker_ops_threshold_alerts_total,
)

logger = get_logger(__name__)

_RATE_BUCKET_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local now_ms = tonumber(ARGV[3])
local data = redis.call("HMGET", key, "tokens", "ts_ms")
local tokens = tonumber(data[1])
local ts_ms = tonumber(data[2])
if tokens == nil or ts_ms == nil then
    tokens = capacity
    ts_ms = now_ms
else
    local elapsed = math.max(0, now_ms - ts_ms) / 1000.0
    tokens = math.min(capacity, tokens + elapsed * rate)
    ts_ms = now_ms
end
if tokens >= 1.0 then
    tokens = tokens - 1.0
    redis.call("HMSET", key, "tokens", tostring(tokens), "ts_ms", tostring(ts_ms))
    redis.call("PEXPIRE", key, 60000)
    return {1, 0}
end
local wait_ms = math.ceil(((1.0 - tokens) / rate) * 1000.0)
redis.call("HMSET", key, "tokens", tostring(tokens), "ts_ms", tostring(ts_ms))
redis.call("PEXPIRE", key, 60000)
return {0, wait_ms}
"""

_SLIDING_OPS_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local cutoff_ms = now_ms - 1000
local member = ARGV[2]
redis.call("ZREMRANGEBYSCORE", key, 0, cutoff_ms)
redis.call("ZADD", key, now_ms, member)
redis.call("PEXPIRE", key, 5000)
return redis.call("ZCARD", key)
"""

_LOCAL_LOCK = threading.Lock()
_LOCAL_BUCKETS: dict[str, tuple[float, float]] = {}
_LOCAL_OPS_TIMESTAMPS: dict[str, deque[float]] = {}
_LAST_ALERT_LOG_AT: dict[str, float] = {}
_OPS_SEQ = 0


def clear_shared_rate_limiters() -> None:
    """Test helper to reset process-local token buckets and exchange OPS counters."""
    global _OPS_SEQ
    with _LOCAL_LOCK:
        _LOCAL_BUCKETS.clear()
        _LOCAL_OPS_TIMESTAMPS.clear()
        _LAST_ALERT_LOG_AT.clear()
        _OPS_SEQ = 0


class AsyncTokenBucketLimiter:
    """Thread/async-safe local token bucket limiter (event-loop independent lock)."""

    def __init__(self, rate_per_second: float, capacity: int | None = None) -> None:
        self.rate = max(float(rate_per_second), 0.1)
        self.capacity = float(capacity or max(1, int(self.rate)))
        self.tokens = self.capacity
        self.updated_at = time.monotonic()
        self._lock = threading.Lock()

    async def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self.updated_at)
                self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
                self.updated_at = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                wait_seconds = (1.0 - self.tokens) / self.rate
            await asyncio.sleep(wait_seconds)


class SharedRedisTokenBucket:
    """Redis-backed shared token bucket keyed by logical bucket name with local shared fallback."""

    def __init__(
        self,
        name: str,
        *,
        rate_per_second: float,
        capacity: int | None = None,
    ) -> None:
        self.name = name
        self.rate = max(float(rate_per_second), 0.1)
        self.capacity = float(capacity or max(1, int(self.rate)))
        self.redis_key = f"rl:bucket:{name}"

    def _effective_local_rate_capacity(self) -> tuple[float, float]:
        """M-23: derate the local fallback when Redis is configured but
        unreachable, so N processes do not each spend the full budget."""
        if getattr(self, "_redis_degraded", False):
            return max(0.1, self.rate / 4.0), max(1.0, self.capacity / 4.0)
        return self.rate, self.capacity

    def _try_acquire_local(self) -> float:
        """Consume 1 local shared token or return wait seconds."""
        rate, capacity = self._effective_local_rate_capacity()
        now = time.monotonic()
        with _LOCAL_LOCK:
            tokens, updated_at = _LOCAL_BUCKETS.get(self.name, (capacity, now))
            elapsed = max(0.0, now - updated_at)
            tokens = min(capacity, tokens + elapsed * rate)
            if tokens >= 1.0:
                _LOCAL_BUCKETS[self.name] = (tokens - 1.0, now)
                return 0.0
            _LOCAL_BUCKETS[self.name] = (tokens, now)
            return max(0.005, (1.0 - tokens) / rate)

    async def try_acquire_wait_seconds(self) -> float:
        """Consume 1 token globally if available; otherwise return seconds to wait."""
        redis = await get_redis()
        # M-23: derate the local fallback 4x when Redis is configured but
        # unreachable in multi-process/production deployments, so N processes
        # do not each spend the full budget. Single-process local dev
        # (in-process monitors, no separate workers) uses the full local bucket.
        from app.core.config import get_settings

        _settings = get_settings()
        single_process_dev = _settings.environment == "development" and bool(_settings.inprocess_monitors_enabled)
        self._redis_degraded = (
            redis is None
            and _settings.environment != "test"
            and not single_process_dev
            and bool(_settings.redis_url)
        )
        if redis is not None and callable(getattr(redis, "eval", None)):
            try:
                now_ms = int(time.time() * 1000)
                res = await redis.eval(
                    _RATE_BUCKET_LUA,
                    1,
                    self.redis_key,
                    str(self.rate),
                    str(self.capacity),
                    str(now_ms),
                )
                if isinstance(res, (list, tuple)) and len(res) >= 2:
                    allowed = int(res[0])
                    wait_ms = max(0, int(res[1]))
                    if allowed == 1:
                        return 0.0
                    return max(0.005, wait_ms / 1000.0)
            except NotImplementedError:
                pass
            except Exception:
                invalidate_redis()

        return self._try_acquire_local()

    async def acquire(self) -> None:
        while True:
            wait_seconds = await self.try_acquire_wait_seconds()
            if wait_seconds <= 0.0:
                return
            await asyncio.sleep(wait_seconds)


async def record_exchange_ops_and_check_alert(
    exchange: str,
    *,
    ops_limit: int = 10,
    alert_threshold_pct: float = 80.0,
    warn_cooldown_seconds: float = 10.0,
) -> dict[str, Any]:
    """Record one order operation for `exchange`, update Prometheus OPS gauges, and check >=80% alert threshold."""
    global _OPS_SEQ
    exch = (exchange or "NFO").strip().upper() or "NFO"
    effective_cap = max(1, min(10, int(ops_limit)))
    current_ops: int | None = None

    redis = await get_redis()
    now_ms = int(time.time() * 1000)
    with _LOCAL_LOCK:
        _OPS_SEQ += 1
        seq = _OPS_SEQ

    if redis is not None and callable(getattr(redis, "eval", None)):
        try:
            ops_key = f"rl:ops:{exch}"
            member = f"{now_ms}:{seq}"
            cnt = await redis.eval(_SLIDING_OPS_LUA, 1, ops_key, str(now_ms), member)
            current_ops = max(1, int(cnt))
        except NotImplementedError:
            current_ops = None
        except Exception:
            invalidate_redis()
            current_ops = None

    now_mono = time.monotonic()
    if current_ops is None:
        cutoff = now_mono - 1.0
        with _LOCAL_LOCK:
            win = _LOCAL_OPS_TIMESTAMPS.setdefault(exch, deque())
            while win and win[0] < cutoff:
                win.popleft()
            win.append(now_mono)
            current_ops = len(win)

    ratio = current_ops / float(effective_cap)
    broker_exchange_ops_current.labels(exchange=exch).set(current_ops)
    broker_exchange_ops_ratio.labels(exchange=exch).set(ratio)

    threshold_ops = effective_cap * (float(alert_threshold_pct) / 100.0)
    threshold_breached = float(current_ops) >= threshold_ops
    if threshold_breached:
        broker_ops_threshold_alerts_total.labels(exchange=exch).inc()
        should_log = False
        with _LOCAL_LOCK:
            last_log = _LAST_ALERT_LOG_AT.get(exch, 0.0)
            if (now_mono - last_log) >= warn_cooldown_seconds:
                _LAST_ALERT_LOG_AT[exch] = now_mono
                should_log = True
        if should_log:
            logger.warning(
                "exchange_ops_threshold_approaching",
                exchange=exch,
                current_ops=current_ops,
                ops_limit=effective_cap,
                utilization_pct=round(ratio * 100.0, 1),
            )

    return {
        "exchange": exch,
        "current_ops": current_ops,
        "ops_limit": effective_cap,
        "utilization_ratio": round(ratio, 4),
        "threshold_breached": threshold_breached,
    }


def get_exchange_ops_snapshot(exchanges: tuple[str, ...] = ("NFO", "BFO", "NSE", "BSE")) -> dict[str, dict[str, Any]]:
    """Return process-local sliding-window 1s OPS counts for quick diagnostics/health endpoints."""
    cutoff = time.monotonic() - 1.0
    out: dict[str, dict[str, Any]] = {}
    with _LOCAL_LOCK:
        for exch in exchanges:
            win = _LOCAL_OPS_TIMESTAMPS.get(exch)
            if win:
                while win and win[0] < cutoff:
                    win.popleft()
                cnt = len(win)
            else:
                cnt = 0
            out[exch] = {"current_ops": cnt}
    return out


_OPS_BUCKETS: dict[str, SharedRedisTokenBucket] = {}


async def acquire_exchange_ops(
    exchange: str,
    *,
    ops_limit: int = 10,
    max_wait_seconds: float = 2.0,
) -> None:
    """M-23: blocking shared per-exchange OPS bucket across ALL brokers.

    One bucket per exchange (not per broker) enforces the SEBI 10 OPS cap
    globally; order submission waits for a slot and fails closed with
    OPS_LIMIT_EXCEEDED if none frees up within ``max_wait_seconds``.
    """
    exch = (exchange or "NFO").strip().upper() or "NFO"
    effective_cap = max(1, min(10, int(ops_limit)))
    bucket = _OPS_BUCKETS.get(exch)
    if bucket is None or bucket.rate != float(effective_cap):
        bucket = SharedRedisTokenBucket(
            f"ops:shared:{exch}", rate_per_second=float(effective_cap), capacity=effective_cap
        )
        _OPS_BUCKETS[exch] = bucket
    deadline = time.monotonic() + max(0.05, max_wait_seconds)
    while True:
        wait_seconds = await bucket.try_acquire_wait_seconds()
        if wait_seconds <= 0.0:
            return
        if time.monotonic() + wait_seconds > deadline:
            raise BrokerError(
                f"Exchange OPS limit ({effective_cap}/s) reached for {exch}; order not submitted",
                code="OPS_LIMIT_EXCEEDED",
            )
        await asyncio.sleep(wait_seconds)


async def set_shared_cooldown(name: str, seconds: float) -> None:
    """M-23: publish a broker cooldown so other processes slow down too."""
    redis = await get_redis()
    if redis is None:
        return
    try:
        await redis.set(f"rl:cooldown:{name}", "1", ex=max(1, int(seconds) + 1))
    except Exception:
        invalidate_redis()


async def shared_cooldown_remaining(name: str) -> float:
    redis = await get_redis()
    if redis is None:
        return 0.0
    try:
        ttl = await redis.ttl(f"rl:cooldown:{name}")
        return float(ttl) if ttl and ttl > 0 else 0.0
    except Exception:
        invalidate_redis()
        return 0.0
