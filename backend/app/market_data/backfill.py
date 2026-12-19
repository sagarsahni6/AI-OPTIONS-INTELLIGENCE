"""Rate-limit aware nightly historical candle backfill & corporate-action adjustment.

E4: broker bars are authoritative. Recorder-written provisional candles
(provenance=RECORDER_PROVISIONAL) are overwritten with true broker OHLCV;
broker-sourced bars are never degraded by later backfills.

E9: per-contract gap repair. Minutes the recorder missed (see the
``recording_gaps`` ledger) cannot recover bid/ask, but Angel historical
candles can restore the price path: OptionContractHistory rows are written
with data_source=ANGEL_HISTORICAL_BACKFILL and NULL bid/ask so ML labels
(which require two-sided quotes) exclude them while backtests keep
continuity.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.market_data.corporate_actions import apply_pending_corporate_actions
from app.market_data.ingestion.service import MarketDataService
from app.market_data.recorder import resolve_spot_instrument, resolve_tracked_underlyings
from app.models.market import Instrument, MarketCandle, OptionContractHistory, RecordingGap

logger = get_logger(__name__)

RECORDER_PROVISIONAL = "RECORDER_PROVISIONAL"
CONTRACT_BACKFILL_SOURCE = "ANGEL_HISTORICAL_BACKFILL"


async def backfill_historical_candles(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    underlyings: tuple[str, ...] | None = None,
    timeframes: tuple[str, ...] = ("1D", "5m"),
    lookback_days: int = 30,
    pace_delay_seconds: float = 0.0,
) -> dict[str, Any]:
    """Backfill spot/equity OHLCV candles respecting broker rate limits & corporate actions.

    Broker bars overwrite recorder-provisional bars for the same timestamp
    (E4); timestamps with an existing broker-authoritative bar are skipped.
    """
    mkt = MarketDataService(broker)
    await mkt.ensure_instruments_synced(db)
    targets = await resolve_tracked_underlyings(db, explicit_underlyings=underlyings)

    to_dt = utc_now()
    from_dt = to_dt - timedelta(days=max(1, int(lookback_days)))
    inserted_candles = 0
    overwritten_candles = 0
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
                existing_rows = (
                    await db.scalars(
                        select(MarketCandle).where(
                            MarketCandle.instrument_id == inst.id,
                            MarketCandle.timeframe == tf,
                            MarketCandle.candle_ts >= tf_from,
                        )
                    )
                ).all()
                existing_by_ts = {to_utc(c.candle_ts): c for c in existing_rows}
                for bar in bars:
                    bar_utc = to_utc(bar.candle_ts_utc)
                    existing = existing_by_ts.get(bar_utc)
                    if existing is not None and existing.provenance != RECORDER_PROVISIONAL:
                        continue  # broker-authoritative bar already stored
                    if existing is not None:
                        existing.open_price = bar.open_price
                        existing.high_price = bar.high_price
                        existing.low_price = bar.low_price
                        existing.close_price = bar.close_price
                        existing.volume = int(bar.volume or 0)
                        existing.open_interest = bar.open_interest
                        existing.provenance = bar.provenance.value
                        overwritten_candles += 1
                        continue
                    existing_by_ts[bar_utc] = MarketCandle(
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
                    db.add(existing_by_ts[bar_utc])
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
            "overwritten_provisional_candles": overwritten_candles,
            "corporate_actions": ca_res,
            "errors": errors[:10],
        },
    )
    await db.commit()
    return {
        "status": "completed",
        "processed_pairs": processed_pairs,
        "inserted_candles": inserted_candles,
        "overwritten_provisional_candles": overwritten_candles,
        "corporate_actions": ca_res,
        "errors": errors,
    }


async def backfill_contract_history_gaps(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    session_date: date | None = None,
    strike_radius: int = 17,
    pace_delay_seconds: float = 0.35,
    max_contracts: int = 400,
) -> dict[str, Any]:
    """Repair recorder gap windows with per-contract broker candles (E9).

    For each RecordingGap on the session date, fetch 1m historical candles
    for contracts within ±strike_radius of the day's recorded ATM range and
    write OptionContractHistory rows (bid/ask NULL, honest provenance).
    Existing recorder/tick rows are never overwritten.
    """
    target_date = session_date or utc_now().astimezone(IST).date()
    day_start = to_utc(datetime.combine(target_date, datetime.min.time(), tzinfo=IST))
    day_end = day_start + timedelta(days=1)
    gaps = (
        await db.scalars(
            select(RecordingGap)
            .where(RecordingGap.gap_start_ts >= day_start, RecordingGap.gap_start_ts < day_end)
            .order_by(RecordingGap.underlying_name, RecordingGap.gap_start_ts)
        )
    ).all()
    if not gaps:
        return {"status": "no_gaps", "session_date": target_date.isoformat(), "contracts_backfilled": 0}

    inserted = 0
    contracts_touched: set[str] = set()
    errors: list[str] = []
    by_underlying: dict[str, list[RecordingGap]] = {}
    for gap in gaps:
        by_underlying.setdefault(gap.underlying_name, []).append(gap)

    for u_name, u_gaps in by_underlying.items():
        # Contracts that were recorded at any point today define the repair set
        # (bounded, and exactly the strikes backtests will look for).
        recorded = (
            await db.execute(
                select(
                    OptionContractHistory.expiry_date,
                    OptionContractHistory.strike_price,
                    OptionContractHistory.option_type,
                    OptionContractHistory.instrument_id,
                )
                .where(
                    OptionContractHistory.underlying_name == u_name,
                    OptionContractHistory.bar_ts >= day_start,
                    OptionContractHistory.bar_ts < day_end,
                )
                .distinct()
            )
        ).all()
        if not recorded:
            continue
        inst_ids = {r.instrument_id for r in recorded}
        instruments = {
            i.id: i
            for i in (await db.scalars(select(Instrument).where(Instrument.id.in_(inst_ids)))).all()
        }
        gap_windows = [(to_utc(g.gap_start_ts), to_utc(g.gap_end_ts) + timedelta(minutes=1)) for g in u_gaps]
        window_start = min(w[0] for w in gap_windows)
        window_end = max(w[1] for w in gap_windows)

        for row in recorded:
            if len(contracts_touched) >= max_contracts:
                break
            inst = instruments.get(row.instrument_id)
            if inst is None:
                continue
            try:
                if pace_delay_seconds > 0:
                    await asyncio.sleep(pace_delay_seconds)
                bars = await broker.get_historical_candles(
                    inst.exchange, inst.token, "1m", window_start, window_end
                )
            except Exception as exc:
                errors.append(f"{inst.trading_symbol}:{exc}")
                logger.warning("contract_gap_backfill_failed", symbol=inst.trading_symbol, error=str(exc))
                continue
            if not bars:
                continue
            existing_ts = {
                to_utc(t)
                for t in (
                    await db.scalars(
                        select(OptionContractHistory.bar_ts).where(
                            OptionContractHistory.underlying_name == u_name,
                            OptionContractHistory.expiry_date == row.expiry_date,
                            OptionContractHistory.strike_price == row.strike_price,
                            OptionContractHistory.option_type == row.option_type,
                            OptionContractHistory.timeframe == "1m",
                            OptionContractHistory.bar_ts >= window_start,
                            OptionContractHistory.bar_ts < window_end,
                        )
                    )
                ).all()
            }
            wrote = False
            for bar in bars:
                bar_utc = to_utc(bar.candle_ts_utc)
                if bar_utc in existing_ts:
                    continue
                if not any(ws <= bar_utc < we for ws, we in gap_windows):
                    continue
                db.add(
                    OptionContractHistory(
                        bar_ts=bar_utc,
                        instrument_id=inst.id,
                        underlying_name=u_name,
                        expiry_date=row.expiry_date,
                        strike_price=row.strike_price,
                        option_type=row.option_type,
                        timeframe="1m",
                        open_price=bar.open_price,
                        high_price=bar.high_price,
                        low_price=bar.low_price,
                        close_price=bar.close_price,
                        bid_price=None,
                        ask_price=None,
                        has_two_sided_quote=False,
                        volume=0,
                        volume_delta=int(bar.volume or 0),
                        open_interest=int(bar.open_interest or 0),
                        implied_volatility=None,
                        data_source=CONTRACT_BACKFILL_SOURCE,
                        provenance="DELAYED",
                    )
                )
                inserted += 1
                wrote = True
            if wrote:
                contracts_touched.add(inst.trading_symbol)

    await db.commit()
    await record_audit_log(
        db,
        action="CONTRACT_HISTORY_GAP_BACKFILL",
        resource_type="option_contract_history",
        actor_user_id=None,
        details={
            "session_date": target_date.isoformat(),
            "gap_windows": len(gaps),
            "contracts_backfilled": len(contracts_touched),
            "rows_inserted": inserted,
            "errors": errors[:10],
        },
    )
    await db.commit()
    return {
        "status": "completed",
        "session_date": target_date.isoformat(),
        "gap_windows": len(gaps),
        "contracts_backfilled": len(contracts_touched),
        "rows_inserted": inserted,
        "errors": errors,
    }
