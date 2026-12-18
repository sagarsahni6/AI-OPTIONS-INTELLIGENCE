"""Rate-limit aware nightly historical candle backfill & corporate-action adjustment."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter
from app.core.logging import get_logger
from app.core.time_utils import to_utc, utc_now
from app.market_data.corporate_actions import apply_pending_corporate_actions
from app.market_data.ingestion.service import MarketDataService
from app.market_data.recorder import resolve_spot_instrument, resolve_tracked_underlyings
from app.models.market import MarketCandle

logger = get_logger(__name__)


async def backfill_historical_candles(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    underlyings: tuple[str, ...] | None = None,
    timeframes: tuple[str, ...] = ("1D", "5m"),
    lookback_days: int = 30,
    pace_delay_seconds: float = 0.0,
) -> dict[str, Any]:
    """Backfill spot/equity OHLCV candles respecting broker rate limits & corporate actions."""
    mkt = MarketDataService(broker)
    await mkt.ensure_instruments_synced(db)
    targets = await resolve_tracked_underlyings(db, explicit_underlyings=underlyings)

    to_dt = utc_now()
    from_dt = to_dt - timedelta(days=max(1, int(lookback_days)))
    inserted_candles = 0
    errors: list[str] = []
    processed_pairs: list[str] = []

    for sym in targets:
        inst = await resolve_spot_instrument(db, sym)
        if inst is None:
            continue
        for tf in timeframes:
            try:
                if pace_delay_seconds > 0:
                    await asyncio.sleep(pace_delay_seconds)
                tf_from = from_dt if tf != "5m" else max(from_dt, to_dt - timedelta(days=min(lookback_days, 10)))
                bars = await broker.get_historical_candles(inst.exchange, inst.token, tf, tf_from, to_dt)
                if not bars:
                    continue
                existing_ts = set(
                    (
                        await db.scalars(
                            select(MarketCandle.candle_ts).where(
                                MarketCandle.instrument_id == inst.id,
                                MarketCandle.timeframe == tf,
                                MarketCandle.candle_ts >= tf_from,
                            )
                        )
                    ).all()
                )
                normalized_existing = {to_utc(t) for t in existing_ts}
                for bar in bars:
                    bar_utc = to_utc(bar.candle_ts_utc)
                    if bar_utc in normalized_existing:
                        continue
                    normalized_existing.add(bar_utc)
                    db.add(
                        MarketCandle(
                            candle_ts=bar_utc,
                            instrument_id=inst.id,
                            timeframe=tf,
                            open_price=bar.open_price,
                            high_price=bar.high_price,
                            low_price=bar.low_price,
                            close_price=bar.close_price,
                            volume=int(bar.volume or 0),
                            open_interest=bar.open_interest,
                            provenance=bar.provenance.value,
                        )
                    )
                    inserted_candles += 1
                processed_pairs.append(f"{sym}:{tf}")
            except Exception as exc:
                msg = f"{sym}:{tf}:{exc}"
                errors.append(msg)
                logger.warning("nightly_backfill_pair_failed", symbol=sym, timeframe=tf, error=str(exc))

    await db.commit()
    ca_res = await apply_pending_corporate_actions(db)
    await record_audit_log(
        db,
        action="NIGHTLY_CANDLE_BACKFILL",
        resource_type="market_candles",
        actor_user_id=None,
        details={
            "processed_pairs": len(processed_pairs),
            "inserted_candles": inserted_candles,
            "corporate_actions": ca_res,
            "errors": errors[:10],
        },
    )
    await db.commit()
    return {
        "status": "completed",
        "processed_pairs": processed_pairs,
        "inserted_candles": inserted_candles,
        "corporate_actions": ca_res,
        "errors": errors,
    }
