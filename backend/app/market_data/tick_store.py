"""Batched TimescaleDB MarketTick persistence and SmartWebSocketV2 token-budget enforcement."""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.angel_one.websocket import NormalizedTick
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import to_utc
from app.models.market import Instrument, MarketTick

logger = get_logger(__name__)

MAX_WS_TOKENS_PER_SESSION = 1000
_T = TypeVar("_T")

# Process-wide tick-writer observability (E8): buffer drops and sequence
# gaps used to be silent; they are now counted and surfaced via
# get_tick_writer_stats() into recorder health.
_STATS_LOCK = threading.Lock()
_TICK_STATS: dict[str, int] = {
    "enqueued": 0,
    "dropped_buffer_overflow": 0,
    "dropped_requeue_overflow": 0,
    "sequence_gaps": 0,
    "sequence_missing": 0,
    "flushed": 0,
    "flush_failures": 0,
}
_LAST_SEQUENCE: dict[str, int] = {}


def _bump_stat(name: str, amount: int = 1) -> None:
    with _STATS_LOCK:
        _TICK_STATS[name] = _TICK_STATS.get(name, 0) + amount


def get_tick_writer_stats() -> dict[str, int]:
    """Snapshot of tick-writer counters (drops, sequence gaps, flushes)."""
    with _STATS_LOCK:
        return dict(_TICK_STATS)


def _track_sequence(tick: NormalizedTick) -> None:
    seq = tick.sequence_no
    if seq is None or not tick.token:
        return
    with _STATS_LOCK:
        prev = _LAST_SEQUENCE.get(tick.token)
        if prev is not None and seq > prev + 1:
            _TICK_STATS["sequence_gaps"] += 1
            _TICK_STATS["sequence_missing"] += seq - prev - 1
        if prev is None or seq > prev:
            _LAST_SEQUENCE[tick.token] = seq


def enforce_ws_token_budget(
    items: Sequence[_T],
    *,
    existing_count: int = 0,
    max_tokens: int | None = None,
) -> tuple[list[_T], int]:
    """Enforce hard SmartWebSocketV2 <= 1,000 tokens/session ceiling; return (admitted, dropped)."""
    configured = max_tokens if max_tokens is not None else get_settings().ws_max_tokens_per_session
    cap = max(1, min(MAX_WS_TOKENS_PER_SESSION, int(configured)))
    remaining = max(0, cap - max(0, int(existing_count)))
    admitted = list(items[:remaining])
    dropped = max(0, len(items) - len(admitted))
    if dropped > 0:
        logger.warning(
            "ws_token_budget_enforced",
            cap=cap,
            existing_count=existing_count,
            admitted=len(admitted),
            dropped=dropped,
        )
    return admitted, dropped


async def persist_normalized_ticks(
    db: AsyncSession,
    ticks: Sequence[NormalizedTick],
    *,
    inst_id_by_token: dict[str, uuid.UUID] | None = None,
    provenance: str = "LIVE",
) -> int:
    """Persist NormalizedTick batch into MarketTick hypertable resolving Instrument IDs once."""
    if not ticks:
        return 0
    id_map: dict[str, uuid.UUID] = dict(inst_id_by_token or {})
    missing_tokens = {t.token for t in ticks if t.token and t.token not in id_map}
    if missing_tokens:
        rows = (
            await db.execute(
                select(Instrument.token, Instrument.id).where(Instrument.token.in_(missing_tokens))
            )
        ).all()
        for tok, iid in rows:
            id_map[str(tok)] = iid

    inserted = 0
    for tick in ticks:
        inst_id = id_map.get(tick.token)
        if inst_id is None or tick.ltp <= Decimal("0") or tick.exchange_ts_utc is None:
            continue  # no exchange timestamp -> cannot place the tick in time (H1)
        db.add(
            MarketTick(
                tick_ts=to_utc(tick.exchange_ts_utc),
                instrument_id=inst_id,
                ltp=tick.ltp,
                bid_price=tick.bid_price,
                ask_price=tick.ask_price,
                bid_qty=tick.bid_qty,
                ask_qty=tick.ask_qty,
                volume=tick.volume,
                open_interest=tick.open_interest,
                provenance=provenance,
                sequence_no=tick.sequence_no,
            )
        )
        inserted += 1

    if inserted > 0:
        await db.commit()
    return inserted


class AsyncTickBatchWriter:
    """Thread-safe in-memory tick accumulator flushing batches into TimescaleDB MarketTick."""

    def __init__(
        self,
        *,
        max_batch_size: int = 50,
        flush_interval_seconds: float = 2.0,
        max_buffer_size: int = 10_000,
    ) -> None:
        self.max_batch_size = max(1, int(max_batch_size))
        self.flush_interval_seconds = max(0.1, float(flush_interval_seconds))
        self.max_buffer_size = max(100, int(max_buffer_size))
        self._buffer: deque[NormalizedTick] = deque(maxlen=self.max_buffer_size)
        self._lock = threading.Lock()
        self._last_flush_mono = time.monotonic()

    def enqueue(self, tick: NormalizedTick) -> None:
        if tick.ltp <= Decimal("0") or not tick.token:
            return
        _track_sequence(tick)
        _bump_stat("enqueued")
        with self._lock:
            if len(self._buffer) >= self.max_buffer_size:
                _bump_stat("dropped_buffer_overflow")
            self._buffer.append(tick)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._buffer)

    def should_flush(self) -> bool:
        with self._lock:
            if not self._buffer:
                return False
            if len(self._buffer) >= self.max_batch_size:
                return True
            return (time.monotonic() - self._last_flush_mono) >= self.flush_interval_seconds

    def pop_batch(self, limit: int = 500) -> list[NormalizedTick]:
        with self._lock:
            batch: list[NormalizedTick] = []
            while self._buffer and len(batch) < limit:
                batch.append(self._buffer.popleft())
            self._last_flush_mono = time.monotonic()
            return batch

    def requeue_front(self, batch: Sequence[NormalizedTick]) -> None:
        with self._lock:
            for item in reversed(batch):
                if len(self._buffer) < self.max_buffer_size:
                    self._buffer.appendleft(item)
                else:
                    _bump_stat("dropped_requeue_overflow")

    async def flush(
        self,
        db: AsyncSession,
        *,
        inst_id_by_token: dict[str, uuid.UUID] | None = None,
        provenance: str = "LIVE",
        max_items: int = 500,
    ) -> int:
        batch = self.pop_batch(limit=max_items)
        if not batch:
            return 0
        try:
            inserted = await persist_normalized_ticks(
                db,
                batch,
                inst_id_by_token=inst_id_by_token,
                provenance=provenance,
            )
            _bump_stat("flushed", inserted)
            return inserted
        except Exception as exc:
            try:
                await db.rollback()
            except Exception:
                pass
            _bump_stat("flush_failures")
            self.requeue_front(batch)
            logger.warning("tick_batch_flush_failed", count=len(batch), error=str(exc))
            return 0


def build_token_id_map(meta_map: dict[str, dict[str, Any]]) -> dict[str, uuid.UUID]:
    out: dict[str, uuid.UUID] = {}
    for tok, info in meta_map.items():
        raw_id = info.get("instrument_id") or info.get("id")
        if raw_id:
            try:
                out[tok] = raw_id if isinstance(raw_id, uuid.UUID) else uuid.UUID(str(raw_id))
            except ValueError:
                continue
    return out
