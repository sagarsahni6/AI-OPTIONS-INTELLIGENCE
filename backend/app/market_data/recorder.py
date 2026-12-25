"""1-minute market-history recorder: option chains, contract bars, Greeks.

Hardened per the 2026-12-19 History Recorder audit:

- E1: recorded IV/rho wired to the keys the analyzer actually emits;
  missing bid/ask stored as NULL with an explicit two-sided-quote flag
  (never silently replaced by LTP); bid/ask quantities and per-leg
  exchange quote timestamps persisted in the typed tables.
- E2: nearest ``recorder_expiries_to_record`` expiries recorded per cycle;
  typed contract history covers ATM ± ``recorder_strike_radius`` plus any
  strike with OI or volume activity.
- E3: cycles are anchored to wall-clock minute boundaries by the caller;
  build start/finish and per-leg quote-timestamp spread are stored, and
  missed minutes are written to the ``recording_gaps`` ledger.
- E5: single-writer lease (Redis with process-local fallback) plus
  dialect-aware ``ON CONFLICT DO NOTHING`` inserts backed by unique
  constraints, so the in-process loop and Celery beat cannot double-write.
- E6: PAPER/mock chains are skipped unless ``record_paper_chains`` is set,
  so mock data cannot silently enter the recorded-evidence tables.
- E8: :func:`get_recorder_health` / :func:`check_recorder_stall` expose
  snapshot age + per-underlying completeness and emit a deduped
  MARKET_DATA_STALE alert (Telegram via the notification service) when
  recording stalls during market hours.
- E10: :func:`record_tick_contract_bars` persists true tick-aggregated
  1-minute contract bars (real OHLC + traded-volume delta) for the
  near-ATM contracts the streamer subscribes to.

Recording is fail-soft throughout: a bad underlying, a lost lease or a
constraint race logs and continues; it must never crash the trading loop.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import case, desc, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.brokers.base import BrokerAdapter
from app.core.config import get_settings
from app.core.locks import (
    acquire_sqlite_write_lock,
    release_lease,
    renew_lease,
    try_acquire_lease,
)
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.greeks.bsm import time_to_expiry_years
from app.models.analytics import GreeksSnapshot, VolatilitySnapshot
from app.models.market import (
    Instrument,
    MarketCandle,
    OptionChainSnapshot,
    OptionContractHistory,
    RecordingGap,
)

logger = get_logger(__name__)

_CORE_INDEX_UNDERLYINGS: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "FINNIFTY")

RECORDER_LEASE_KEY = "market_data:history_recorder"
_RECORDER_OWNER = f"recorder:{uuid.uuid4().hex[:12]}"

# NSE regular session (IST). Recording follows monitors_active (which adds a
# post-close buffer); completeness is measured against the regular session.
_SESSION_OPEN_IST = time(9, 15)
_SESSION_CLOSE_IST = time(15, 30)
_SESSION_MINUTES = 375


def _floor_1m_utc(dt: datetime) -> datetime:
    dt_utc = to_utc(dt)
    return dt_utc.replace(second=0, microsecond=0)


def _floor_5m_utc(dt: datetime) -> datetime:
    dt_utc = to_utc(dt)
    return dt_utc.replace(minute=(dt_utc.minute // 5) * 5, second=0, microsecond=0)


def seconds_until_next_minute_boundary(now: datetime | None = None) -> float:
    """Seconds to sleep so the next recorder cycle starts on a minute edge (E3)."""
    current = to_utc(now or utc_now())
    nxt = current.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return max(0.05, (nxt - current).total_seconds())


def _dec_or_none(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(str(value))) if isinstance(value, str) else int(value)
    except Exception:
        return None


def _parse_quote_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return to_utc(value)
    try:
        return to_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except Exception:
        return None


def _leg_iv(leg: dict[str, Any]) -> Decimal | None:
    """IV from the enriched leg (analyzer emits ``iv``; tolerate the long name)."""
    return _dec_or_none(leg.get("iv") if leg.get("iv") is not None else leg.get("implied_volatility"))


def _insert_ignore(db: AsyncSession, model: Any, values: dict[str, Any], index_elements: list[str]) -> Any:
    """Dialect-aware INSERT ... ON CONFLICT DO NOTHING (E5).

    Falls back to a plain ORM add on dialects without upsert support.
    """
    dialect = db.bind.dialect.name if db.bind is not None else ""
    if dialect == "postgresql":
        return pg_insert(model).values(**values).on_conflict_do_nothing(index_elements=index_elements)
    if dialect == "sqlite":
        return sqlite_insert(model).values(**values).on_conflict_do_nothing(index_elements=index_elements)
    return None


async def _add_ignore_conflict(
    db: AsyncSession, model: Any, values: dict[str, Any], index_elements: list[str]
) -> bool:
    """Insert ignoring uniqueness conflicts; returns True when a row was added."""
    stmt = _insert_ignore(db, model, values, index_elements)
    if stmt is None:
        db.add(model(**values))
        return True
    result = await db.execute(stmt)
    return bool(getattr(result, "rowcount", 0))


async def resolve_tracked_underlyings(
    db: AsyncSession,
    *,
    explicit_underlyings: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    """Return index underlyings plus active stock-F&O watchlist names present in Instrument master."""
    if explicit_underlyings:
        return tuple(dict.fromkeys(u.strip().upper() for u in explicit_underlyings if u and u.strip()))

    s = get_settings()
    watchlist = [tok.strip().upper() for tok in (s.stock_fno_watchlist_symbols or "").split(",") if tok.strip()]
    ordered = list(dict.fromkeys([*_CORE_INDEX_UNDERLYINGS, *watchlist]))
    available_rows = (
        await db.scalars(
            select(Instrument.underlying_name)
            .where(
                Instrument.underlying_name.in_(ordered),
                Instrument.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                Instrument.is_active.is_(True),
            )
            .distinct()
        )
    ).all()
    avail_set = {str(u).upper() for u in available_rows}
    filtered = [u for u in ordered if u in avail_set]
    return tuple(filtered or _CORE_INDEX_UNDERLYINGS)


async def resolve_spot_instrument(db: AsyncSession, underlying_name: str) -> Instrument | None:
    """Resolve the active INDEX or EQ spot Instrument row for an underlying symbol."""
    u_name = underlying_name.strip().upper()
    inst = await db.scalar(
        select(Instrument)
        .where(
            Instrument.underlying_name == u_name,
            Instrument.instrument_type.in_(["INDEX", "EQ"]),
            Instrument.is_active.is_(True),
        )
        .limit(1)
    )
    if inst is not None:
        return inst
    return await db.scalar(select(Instrument).where(Instrument.underlying_name == u_name).limit(1))


def is_nse_market_hours(now_utc: datetime | None = None) -> bool:
    from app.core.market_session import get_nse_market_status

    status = get_nse_market_status(now_utc)
    return status.monitors_active


async def _upsert_spot_candle(
    db: AsyncSession,
    *,
    spot_inst_id: Any,
    timeframe: str,
    candle_ts: datetime,
    spot_px: Decimal,
    provenance: str,
) -> bool:
    """Recorder spot candle — provisional until broker backfill overwrites it (E4).

    Atomic ON CONFLICT upsert (audit C2): the old read-modify-write raced
    the unique constraint and could roll back a whole recorder minute.
    The update arm only touches RECORDER_PROVISIONAL rows, so a
    broker-authoritative bar is never degraded.
    """
    dialect = db.bind.dialect.name if db.bind is not None else ""
    if dialect in ("postgresql", "sqlite"):
        # Existence pre-check only decides the "new candle" count; the
        # write itself is atomic regardless of the race outcome.
        existed = await db.scalar(
            select(MarketCandle.id).where(
                MarketCandle.instrument_id == spot_inst_id,
                MarketCandle.timeframe == timeframe,
                MarketCandle.candle_ts == candle_ts,
            )
        )
        insert_fn = pg_insert if dialect == "postgresql" else sqlite_insert
        stmt = (
            insert_fn(MarketCandle)
            .values(
                id=uuid.uuid4(),
                candle_ts=candle_ts,
                instrument_id=spot_inst_id,
                timeframe=timeframe,
                open_price=spot_px,
                high_price=spot_px,
                low_price=spot_px,
                close_price=spot_px,
                volume=0,
                provenance="RECORDER_PROVISIONAL",
            )
            .on_conflict_do_update(
                index_elements=["instrument_id", "timeframe", "candle_ts"],
                set_={
                    "high_price": case(
                        (MarketCandle.high_price < spot_px, spot_px), else_=MarketCandle.high_price
                    ),
                    "low_price": case(
                        (MarketCandle.low_price > spot_px, spot_px), else_=MarketCandle.low_price
                    ),
                    "close_price": spot_px,
                },
                where=MarketCandle.provenance == "RECORDER_PROVISIONAL",
            )
        )
        await db.execute(stmt)
        return existed is None
    existing = await db.scalar(
        select(MarketCandle).where(
            MarketCandle.instrument_id == spot_inst_id,
            MarketCandle.timeframe == timeframe,
            MarketCandle.candle_ts == candle_ts,
        )
    )
    if existing is None:
        db.add(
            MarketCandle(
                candle_ts=candle_ts,
                instrument_id=spot_inst_id,
                timeframe=timeframe,
                open_price=spot_px,
                high_price=spot_px,
                low_price=spot_px,
                close_price=spot_px,
                volume=0,
                provenance="RECORDER_PROVISIONAL",
            )
        )
        return True
    if existing.provenance != "RECORDER_PROVISIONAL":
        return False
    existing.high_price = max(existing.high_price, spot_px)
    existing.low_price = min(existing.low_price, spot_px)
    existing.close_price = spot_px
    return False


def _recorder_snapshot_filter() -> Any:
    """Recorder-written snapshots only (audit C3).

    Analytics on-demand snapshots carry no build timestamps; counting them
    as recorder bars let dashboard polling mask a dead recorder in the
    gap ledger, stall detection and completeness metrics.
    """
    return OptionChainSnapshot.build_started_ts.is_not(None)


async def _write_gap(
    db: AsyncSession,
    *,
    underlying_name: str,
    gap_start: datetime,
    gap_end: datetime,
    reason: str,
) -> int:
    missing = int((gap_end - gap_start).total_seconds() // 60) + 1
    if missing <= 0:
        return 0
    added = await _add_ignore_conflict(
        db,
        RecordingGap,
        {
            "id": uuid.uuid4(),
            "underlying_name": underlying_name,
            "gap_start_ts": gap_start,
            "gap_end_ts": gap_end,
            "missing_minutes": missing,
            "reason": reason,
            "detected_at": utc_now(),
        },
        ["underlying_name", "gap_start_ts"],
    )
    if added:
        logger.warning(
            "history_recording_gap",
            underlying=underlying_name,
            gap_start=gap_start.isoformat(),
            missing_minutes=missing,
            reason=reason,
        )
    return missing


async def _record_gap_if_any(
    db: AsyncSession, *, underlying_name: str, bar_ts: datetime
) -> int:
    """Write a RecordingGap row when recorder minutes before ``bar_ts`` were missed (E3/C3)."""
    prev_ts = await db.scalar(
        select(func.max(OptionChainSnapshot.snapshot_ts)).where(
            OptionChainSnapshot.underlying_name == underlying_name,
            OptionChainSnapshot.snapshot_ts < bar_ts,
            _recorder_snapshot_filter(),
        )
    )
    bar_ist = bar_ts.astimezone(IST)
    session_open_utc = to_utc(datetime.combine(bar_ist.date(), _SESSION_OPEN_IST, tzinfo=IST))
    if prev_ts is None or to_utc(prev_ts).astimezone(IST).date() != bar_ist.date():
        # First recorder bar of the session: minutes between the 09:15 open
        # and this bar were missed too (overnight itself is not a gap).
        if bar_ts <= session_open_utc:
            return 0
        return await _write_gap(
            db,
            underlying_name=underlying_name,
            gap_start=session_open_utc,
            gap_end=bar_ts - timedelta(minutes=1),
            reason="SESSION_START_LATE",
        )
    gap_start = to_utc(prev_ts) + timedelta(minutes=1)
    if gap_start >= bar_ts:
        return 0
    return await _write_gap(
        db,
        underlying_name=underlying_name,
        gap_start=gap_start,
        gap_end=bar_ts - timedelta(minutes=1),
        reason="MISSED_CYCLE",
    )


async def _record_trailing_gap_if_any(
    db: AsyncSession, *, underlying_name: str, session_date: date
) -> int:
    """Record the gap between the last recorder bar and the 15:30 close (C3).

    Only when the session demonstrably ran (at least one recorder bar that
    day) — otherwise a holiday would fabricate a full-day gap.
    """
    day_start_utc = to_utc(datetime.combine(session_date, _SESSION_OPEN_IST, tzinfo=IST))
    last_bar_ts = to_utc(datetime.combine(session_date, _SESSION_CLOSE_IST, tzinfo=IST)) - timedelta(minutes=1)
    last_ts = await db.scalar(
        select(func.max(OptionChainSnapshot.snapshot_ts)).where(
            OptionChainSnapshot.underlying_name == underlying_name,
            OptionChainSnapshot.snapshot_ts >= day_start_utc,
            OptionChainSnapshot.snapshot_ts <= last_bar_ts,
            _recorder_snapshot_filter(),
        )
    )
    if last_ts is None:
        return 0
    gap_start = to_utc(last_ts) + timedelta(minutes=1)
    if gap_start > last_bar_ts:
        return 0
    return await _write_gap(
        db,
        underlying_name=underlying_name,
        gap_start=gap_start,
        gap_end=last_bar_ts,
        reason="SESSION_END_TRAILING",
    )


async def _record_one_expiry(
    db: AsyncSession,
    *,
    chain: dict[str, Any],
    u_name: str,
    spot_inst: Instrument,
    bar_ts: datetime,
    timeframe: str,
    strike_radius: int,
    build_started_ts: datetime,
    build_finished_ts: datetime,
    vol_ctx: dict[str, Any] | None = None,
) -> tuple[int, int, int]:
    """Persist one expiry's chain snapshot + contract bars + Greeks. Returns counts."""
    spot_px = Decimal(str(chain["spot_price"]))
    exp_dt = datetime.fromisoformat(f"{chain['expiry_date']}T00:00:00").date()
    prov = str(chain.get("provenance") or "LIVE")
    strikes = list(chain.get("strikes") or [])
    if not strikes:
        return 0, 0, 0

    # Per-leg quote timestamp spread for this snapshot (E3/R6).
    quote_ts_values: list[datetime] = []
    for row in strikes:
        for opt_type in ("CE", "PE"):
            leg = row.get(opt_type)
            if isinstance(leg, dict):
                qts = _parse_quote_ts(leg.get("quote_ts_utc"))
                if qts is not None:
                    quote_ts_values.append(qts)

    chains_saved = 0
    added = await _add_ignore_conflict(
        db,
        OptionChainSnapshot,
        {
            "id": uuid.uuid4(),
            "snapshot_ts": bar_ts,
            "underlying_instrument_id": spot_inst.id,
            "underlying_name": u_name,
            "expiry_date": exp_dt,
            "spot_price": spot_px,
            "atm_strike": Decimal(str(chain["atm_strike"])),
            "pcr_oi": _dec_or_none(chain.get("pcr_oi")),
            "pcr_volume": _dec_or_none(chain.get("pcr_volume")),
            "chain_payload": {
                "writer": "RECORDER",
                "timeframe": timeframe,
                "synthetic_forward_price": chain.get("synthetic_forward_price"),
                "forward_source": chain.get("forward_source"),
                "flip_method": chain.get("flip_method"),
                "pcr_oi_scope": chain.get("pcr_oi_scope"),
                "atm_iv": chain.get("atm_iv"),
                "next_expiry_atm_iv": chain.get("next_expiry_atm_iv"),
                "iv_term_spread": chain.get("iv_term_spread"),
                "iv_skew_25d": chain.get("iv_skew_25d"),
                "pcr_oi": chain.get("pcr_oi"),
                "pcr_volume": chain.get("pcr_volume"),
                "total_net_gex": chain.get("total_net_gex"),
                "gamma_flip_strike": chain.get("gamma_flip_strike"),
                "oi_resistance_strike": chain.get("oi_resistance_strike"),
                "oi_support_strike": chain.get("oi_support_strike"),
                "oi_resistance_walls": chain.get("oi_resistance_walls"),
                "oi_support_walls": chain.get("oi_support_walls"),
                "wall_headroom": chain.get("wall_headroom"),
                "expected_move_points": chain.get("expected_move_points"),
                "iv_percentile": (vol_ctx or {}).get("iv_percentile"),
                "iv_rank": (vol_ctx or {}).get("iv_rank"),
                "hv_20_pct": (vol_ctx or {}).get("hv_20_pct"),
                "parkinson_hv_pct": (vol_ctx or {}).get("parkinson_hv_pct"),
                "vrp_pct": (vol_ctx or {}).get("iv_hv_spread"),
                "iv_history_status": (vol_ctx or {}).get("iv_history_status"),
                "strikes": strikes,
            },
            "provenance": prov,
            "build_started_ts": build_started_ts,
            "build_finished_ts": build_finished_ts,
            "quotes_min_ts": min(quote_ts_values) if quote_ts_values else None,
            "quotes_max_ts": max(quote_ts_values) if quote_ts_values else None,
        },
        ["underlying_name", "expiry_date", "snapshot_ts"],
    )
    if added:
        chains_saved = 1

    # Centre the typed-history slice on ATM (audit M12): prefer the
    # analyzer's atm_index, else locate atm_strike, else the median strike.
    atm_idx_raw = chain.get("atm_index")
    if atm_idx_raw is not None:
        atm_idx = int(atm_idx_raw)
    else:
        atm_strike_dec = _dec_or_none(chain.get("atm_strike"))
        atm_idx = next(
            (i for i, r in enumerate(strikes) if _dec_or_none(r.get("strike_price")) == atm_strike_dec),
            len(strikes) // 2,
        )
    atm_idx = max(0, min(atm_idx, len(strikes) - 1))
    lo = max(0, atm_idx - strike_radius)
    hi = min(len(strikes), atm_idx + strike_radius + 1)

    inst_rows = (
        await db.scalars(
            select(Instrument).where(
                Instrument.underlying_name == u_name,
                Instrument.expiry_date == exp_dt,
                Instrument.instrument_type.in_(["OPTIDX", "OPTSTK"]),
            )
        )
    ).all()
    inst_by_sym = {i.trading_symbol: i for i in inst_rows}
    t_exp_years = Decimal(str(round(time_to_expiry_years(exp_dt, as_of_utc=bar_ts), 6)))

    # Previous cumulative volumes (same IST day) for per-bar volume deltas (R8).
    day_start_utc = to_utc(
        datetime.combine(bar_ts.astimezone(IST).date(), _SESSION_OPEN_IST, tzinfo=IST)
    )
    prev_rows = (
        await db.execute(
            select(
                OptionContractHistory.strike_price,
                OptionContractHistory.option_type,
                OptionContractHistory.volume,
                OptionContractHistory.bar_ts,
            )
            .where(
                OptionContractHistory.underlying_name == u_name,
                OptionContractHistory.expiry_date == exp_dt,
                OptionContractHistory.timeframe == timeframe,
                OptionContractHistory.bar_ts >= day_start_utc,
                OptionContractHistory.bar_ts < bar_ts,
            )
            .order_by(OptionContractHistory.bar_ts.asc())
        )
    ).all()
    prev_volume: dict[tuple[Decimal, str], int] = {}
    for p_strike, p_type, p_vol, _p_ts in prev_rows:
        prev_volume[(Decimal(str(p_strike)), str(p_type))] = int(p_vol or 0)

    contracts_saved = 0
    greeks_saved = 0
    for idx, row in enumerate(strikes):
        in_slice = lo <= idx < hi
        strike_val = Decimal(str(row["strike_price"]))
        for opt_type in ("CE", "PE"):
            leg = row.get(opt_type)
            if not isinstance(leg, dict):
                continue
            oi_val = _int_or_none(leg.get("open_interest")) or 0
            vol_val = _int_or_none(leg.get("volume")) or 0
            # E2: typed history covers the ATM slice plus any active strike.
            if not in_slice and oi_val <= 0 and vol_val <= 0:
                continue
            t_sym = str(leg.get("trading_symbol") or "")
            target_inst = inst_by_sym.get(t_sym)
            target_inst_id = target_inst.id if target_inst is not None else spot_inst.id
            ltp = _dec_or_none(leg.get("ltp"))
            if ltp is None or ltp <= Decimal("0"):
                # No valid LTP -> no bar. Flooring to the 0.05 tick would
                # record a fabricated price as live evidence (audit H8).
                continue
            bid = _dec_or_none(leg.get("bid_price"))
            ask = _dec_or_none(leg.get("ask_price"))
            two_sided = bool(bid is not None and ask is not None and bid > 0 and ask >= bid)
            quote_ts = _parse_quote_ts(leg.get("quote_ts_utc"))
            quote_age_ms = (
                int((build_finished_ts - quote_ts).total_seconds() * 1000) if quote_ts is not None else None
            )
            iv_dec = _leg_iv(leg)
            iv_status = str(leg.get("iv_status") or ("VALID" if iv_dec is not None else "UNKNOWN"))
            if iv_status != "VALID":
                iv_dec = None  # unmeasured IV is stored as NULL, not a number (H2)
            prev_vol = prev_volume.get((strike_val, opt_type))
            volume_delta = max(0, vol_val - prev_vol) if prev_vol is not None else None

            added_bar = await _add_ignore_conflict(
                db,
                OptionContractHistory,
                {
                    "id": uuid.uuid4(),
                    "bar_ts": bar_ts,
                    "instrument_id": target_inst_id,
                    "underlying_name": u_name,
                    "expiry_date": exp_dt,
                    "strike_price": strike_val,
                    "option_type": opt_type,
                    "timeframe": timeframe,
                    "open_price": ltp,
                    "high_price": ltp,
                    "low_price": ltp,
                    "close_price": ltp,
                    "bid_price": bid,
                    "ask_price": ask,
                    "bid_qty": _int_or_none(leg.get("bid_qty")),
                    "ask_qty": _int_or_none(leg.get("ask_qty")),
                    "quote_ts_utc": quote_ts,
                    "quote_age_ms": quote_age_ms,
                    "has_two_sided_quote": two_sided,
                    "volume": vol_val,
                    "volume_delta": volume_delta,
                    "open_interest": oi_val,
                    "implied_volatility": iv_dec,
                    "data_source": "LIVE_STREAM_RECORDER",
                    "provenance": prov,
                },
                ["underlying_name", "expiry_date", "strike_price", "option_type", "timeframe", "bar_ts"],
            )
            if added_bar:
                contracts_saved += 1

            if target_inst is not None:
                # Persist iv_status + the true pricing model; Greeks from a
                # non-VALID IV are stored as NULL, never as measured values
                # (audit H2). The analyzer already nulls them; enforce here
                # too so no payload shape can smuggle fallback Greeks in.
                iv_valid = iv_status == "VALID" and iv_dec is not None
                added_g = await _add_ignore_conflict(
                    db,
                    GreeksSnapshot,
                    {
                        "id": uuid.uuid4(),
                        "snapshot_ts": bar_ts,
                        "instrument_id": target_inst.id,
                        "spot_price": spot_px,
                        "implied_volatility": iv_dec if iv_valid else None,
                        "delta": _dec_or_none(leg.get("delta")) if iv_valid else None,
                        "gamma": _dec_or_none(leg.get("gamma")) if iv_valid else None,
                        "theta": _dec_or_none(leg.get("theta")) if iv_valid else None,
                        "vega": _dec_or_none(leg.get("vega")) if iv_valid else None,
                        "rho": _dec_or_none(leg.get("rho")) if iv_valid else None,
                        "time_to_expiry_years": t_exp_years,
                        "pricing_model": str(leg.get("pricing_model") or "BSM_EUROPEAN"),
                        "iv_status": iv_status,
                    },
                    ["instrument_id", "snapshot_ts"],
                )
                if added_g:
                    greeks_saved += 1

    return chains_saved, contracts_saved, greeks_saved


async def record_market_history_snapshot(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    underlyings: tuple[str, ...] | None = None,
    strike_radius: int | None = None,
    timeframe: str = "1m",
    now_override_utc: datetime | None = None,
    acquire_lease: bool = True,
) -> dict[str, Any]:
    """Capture 1m option-chain snapshots, Greeks time-series, contract bars & volatility history."""
    settings = get_settings()
    if strike_radius is None:
        strike_radius = int(settings.recorder_strike_radius)

    lease_held = False
    lease_lost = False
    heartbeat_task: asyncio.Task[None] | None = None
    _lease_ttl_s = 240
    if acquire_lease:
        lease_held = await try_acquire_lease(RECORDER_LEASE_KEY, _RECORDER_OWNER, ttl_seconds=_lease_ttl_s)
        if not lease_held:
            return {
                "status": "skipped_lease_held",
                "bar_ts_utc": _floor_1m_utc(now_override_utc or utc_now()).isoformat(),
                "timeframe": timeframe,
                "recorded_underlyings": [],
                "chains_saved": 0,
                "contracts_saved": 0,
                "greeks_saved": 0,
                "candles_saved": 0,
            }

        async def _renew_lease_loop() -> None:
            nonlocal lease_lost
            while True:
                await asyncio.sleep(45.0)
                ok = await renew_lease(RECORDER_LEASE_KEY, _RECORDER_OWNER, ttl_seconds=_lease_ttl_s)
                if not ok:
                    lease_lost = True
                    return

        heartbeat_task = asyncio.create_task(_renew_lease_loop())

    try:
        analytics = AnalyticsService(broker)
        cycle_started = utc_now()
        now = now_override_utc or cycle_started
        bar_ts = _floor_1m_utc(now) if timeframe == "1m" else _floor_5m_utc(now)
        bar_ts_5m = _floor_5m_utc(now)
        # F&O trading ends 15:30 IST: bars at/after the close are static
        # post-close quotes, not tradable minutes (audit M7).
        if bar_ts.astimezone(IST).time() >= _SESSION_CLOSE_IST:
            return {
                "status": "skipped_after_close",
                "bar_ts_utc": bar_ts.isoformat(),
                "timeframe": timeframe,
                "recorded_underlyings": [],
                "chains_saved": 0,
                "contracts_saved": 0,
                "greeks_saved": 0,
                "candles_saved": 0,
            }
        target_underlyings = await resolve_tracked_underlyings(db, explicit_underlyings=underlyings)
        expiries_to_record = max(1, int(settings.recorder_expiries_to_record))

        contracts_saved = 0
        chains_saved = 0
        greeks_saved = 0
        candles_saved = 0
        gaps_detected = 0
        recorded_underlyings: list[str] = []
        skipped_paper: list[str] = []

        from app.notifications.scanner import is_scan_in_progress

        is_live_angel = (
            getattr(broker, "adapter_name", "mock") == "angel_one"
            and settings.environment != "test"
        )
        for sym in target_underlyings:
            if is_live_angel and is_scan_in_progress():
                logger.info("history_recorder_yielding_to_scanner", next_underlying=sym)
                break
            if lease_held and lease_lost:
                logger.warning("history_recorder_lease_lost", underlying=sym)
                break
            u_name = sym.strip().upper()
            # Per-underlying transaction (audit C2): commit each underlying
            # on its own so one bad chain cannot roll back the whole
            # minute for every underlying. Counters merge only after the
            # commit succeeds, and recorded_underlyings lists only
            # underlyings whose rows actually landed.
            u_chains = u_contracts = u_greeks = u_candles = u_gaps = 0
            try:
                build_started = utc_now()
                spot_inst = await analytics.market_svc.get_instrument(db, u_name)
                chain_coro = analytics.get_enriched_option_chain(db, u_name, include_term_structure=True)
                chain = await (asyncio.wait_for(chain_coro, timeout=45.0) if is_live_angel else chain_coro)
                prov = str(chain.get("provenance") or "LIVE")
                if prov != "LIVE" and not settings.record_paper_chains:
                    skipped_paper.append(u_name)
                    logger.info("history_record_skipped_non_live", underlying=u_name, provenance=prov)
                    await db.rollback()
                    continue

                try:
                    vol_ctx = await asyncio.wait_for(
                        analytics.get_volatility(db, u_name, preloaded_chain=chain),
                        timeout=12.0,
                    )
                except Exception:
                    vol_ctx = {}

                # Pre-fetch extra expiry chains BEFORE starting any SQLite write
                # transaction on ``db`` so slow broker HTTP calls never hold the
                # SQLite writer lock (which caused an AB-BA deadlock against
                # _SQLITE_WRITE_LOCKS and stalled ticks/quotes/scans).
                # Skip extra expiries when the cycle already spent >45s so the
                # remaining tracked underlyings still get their nearest snapshot.
                avail = [str(e) for e in (chain.get("available_expiries") or [])]
                nearest = str(chain.get("expiry_date") or "")
                extra_expiries = [e for e in avail if e and e != nearest][: expiries_to_record - 1]
                prefetched_extras: list[tuple[str, dict[str, Any], datetime, datetime]] = []
                elapsed_s = (utc_now() - cycle_started).total_seconds()
                if not (is_live_angel and elapsed_s > 45.0):
                    for extra_exp in extra_expiries:
                        if is_live_angel and (utc_now() - cycle_started).total_seconds() > 55.0:
                            break
                        try:
                            extra_started = utc_now()
                            extra_coro = analytics.get_enriched_option_chain(
                                db,
                                u_name,
                                expiry_date=date.fromisoformat(extra_exp),
                                include_term_structure=False,
                            )
                            extra_chain = await (
                                asyncio.wait_for(extra_coro, timeout=25.0) if is_live_angel else extra_coro
                            )
                            if (
                                str(extra_chain.get("provenance") or "LIVE") != "LIVE"
                                and not settings.record_paper_chains
                            ):
                                continue
                            prefetched_extras.append((extra_exp, extra_chain, extra_started, utc_now()))
                        except Exception as exc:
                            logger.warning(
                                "history_record_extra_expiry_failed",
                                underlying=u_name,
                                expiry=extra_exp,
                                error=str(exc) or type(exc).__name__,
                            )

                # Now acquire _SQLITE_WRITE_LOCKS FIRST and execute all DB writes +
                # commit for this underlying in one short burst with zero HTTP I/O.
                spot_inst_id = spot_inst.id
                async with acquire_sqlite_write_lock(db):
                    u_gaps += await _record_gap_if_any(db, underlying_name=u_name, bar_ts=bar_ts)

                    spot_px = Decimal(str(chain["spot_price"]))
                    if await _upsert_spot_candle(
                        db,
                        spot_inst_id=spot_inst_id,
                        timeframe=timeframe,
                        candle_ts=bar_ts,
                        spot_px=spot_px,
                        provenance=prov,
                    ):
                        u_candles += 1
                    if timeframe != "5m":
                        await _upsert_spot_candle(
                            db,
                            spot_inst_id=spot_inst_id,
                            timeframe="5m",
                            candle_ts=bar_ts_5m,
                            spot_px=spot_px,
                            provenance=prov,
                        )

                    build_finished = utc_now()
                    c_saved, k_saved, g_saved = await _record_one_expiry(
                        db,
                        chain=chain,
                        u_name=u_name,
                        spot_inst=spot_inst,
                        bar_ts=bar_ts,
                        timeframe=timeframe,
                        strike_radius=strike_radius,
                        build_started_ts=build_started,
                        build_finished_ts=build_finished,
                        vol_ctx=vol_ctx,
                    )
                    u_chains += c_saved
                    u_contracts += k_saved
                    u_greeks += g_saved

                    for extra_exp, extra_chain, extra_started, extra_finished in prefetched_extras:
                        try:
                            async with db.begin_nested():
                                c2, k2, g2 = await _record_one_expiry(
                                    db,
                                    chain=extra_chain,
                                    u_name=u_name,
                                    spot_inst=spot_inst,
                                    bar_ts=bar_ts,
                                    timeframe=timeframe,
                                    strike_radius=strike_radius,
                                    build_started_ts=extra_started,
                                    build_finished_ts=extra_finished,
                                )
                                u_chains += c2
                                u_contracts += k2
                                u_greeks += g2
                        except Exception as exc:
                            logger.warning(
                                "history_record_extra_expiry_failed",
                                underlying=u_name,
                                expiry=extra_exp,
                                error=str(exc) or type(exc).__name__,
                            )

                    await db.commit()
                chains_saved += u_chains
                contracts_saved += u_contracts
                greeks_saved += u_greeks
                candles_saved += u_candles
                gaps_detected += u_gaps
                recorded_underlyings.append(u_name)
                if lease_held and (
                    lease_lost or not await renew_lease(RECORDER_LEASE_KEY, _RECORDER_OWNER, ttl_seconds=_lease_ttl_s)
                ):
                    logger.warning("history_recorder_lease_lost", underlying=u_name)
                    break
            except Exception as exc:
                logger.warning(
                    "history_record_underlying_failed",
                    underlying=u_name,
                    error=str(exc) or type(exc).__name__,
                )
                await db.rollback()
                continue

        return {
            "status": "recorded",
            "bar_ts_utc": bar_ts.isoformat(),
            "timeframe": timeframe,
            "recorded_underlyings": recorded_underlyings,
            "skipped_non_live_underlyings": skipped_paper,
            "chains_saved": chains_saved,
            "contracts_saved": contracts_saved,
            "greeks_saved": greeks_saved,
            "candles_saved": candles_saved,
            "gaps_detected_minutes": gaps_detected,
            "cycle_duration_ms": int((utc_now() - cycle_started).total_seconds() * 1000),
        }
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        if lease_held:
            await release_lease(RECORDER_LEASE_KEY, _RECORDER_OWNER)


async def record_tick_contract_bars(
    db: AsyncSession,
    *,
    bars: list[dict[str, Any]],
) -> int:
    """Persist tick-aggregated true-OHLC 1m contract bars (E10).

    Each bar dict: instrument_id, underlying_name, expiry_date, strike_price,
    option_type, bar_ts, open/high/low/close, bid/ask (+qty), volume_delta,
    open_interest, implied_volatility (optional), provenance. Existing
    recorder bars for the same minute are upgraded in place (tick bars carry
    real extremes and traded volume); backfilled bars are never downgraded.
    """
    for attempt in range(2):
        saved = 0
        async with acquire_sqlite_write_lock(db):
            try:
                for bar in bars:
                    bar_ts = _floor_1m_utc(bar["bar_ts"])
                    existing = await db.scalar(
                        select(OptionContractHistory).where(
                            OptionContractHistory.underlying_name == bar["underlying_name"],
                            OptionContractHistory.expiry_date == bar["expiry_date"],
                            OptionContractHistory.strike_price == bar["strike_price"],
                            OptionContractHistory.option_type == bar["option_type"],
                            OptionContractHistory.timeframe == "1m",
                            OptionContractHistory.bar_ts == bar_ts,
                        )
                    )
                    bid = _dec_or_none(bar.get("bid_price"))
                    ask = _dec_or_none(bar.get("ask_price"))
                    two_sided = bool(bid is not None and ask is not None and bid > 0 and ask >= bid)
                    if existing is None:
                        db.add(
                            OptionContractHistory(
                                bar_ts=bar_ts,
                                instrument_id=bar["instrument_id"],
                                underlying_name=bar["underlying_name"],
                                expiry_date=bar["expiry_date"],
                                strike_price=bar["strike_price"],
                                option_type=bar["option_type"],
                                timeframe="1m",
                                open_price=bar["open_price"],
                                high_price=bar["high_price"],
                                low_price=bar["low_price"],
                                close_price=bar["close_price"],
                                bid_price=bid,
                                ask_price=ask,
                                bid_qty=_int_or_none(bar.get("bid_qty")),
                                ask_qty=_int_or_none(bar.get("ask_qty")),
                                quote_ts_utc=_parse_quote_ts(bar.get("quote_ts_utc")),
                                has_two_sided_quote=two_sided,
                                volume=int(bar.get("cumulative_volume") or 0),
                                volume_delta=_int_or_none(bar.get("volume_delta")),
                                open_interest=int(bar.get("open_interest") or 0),
                                implied_volatility=_dec_or_none(bar.get("implied_volatility")),
                                data_source="TICK_AGGREGATED",
                                provenance=str(bar.get("provenance") or "LIVE"),
                            )
                        )
                        saved += 1
                    elif existing.data_source == "LIVE_STREAM_RECORDER":
                        existing.open_price = bar["open_price"]
                        existing.high_price = bar["high_price"]
                        existing.low_price = bar["low_price"]
                        existing.close_price = bar["close_price"]
                        if bid is not None:
                            existing.bid_price = bid
                        if ask is not None:
                            existing.ask_price = ask
                        existing.has_two_sided_quote = two_sided or existing.has_two_sided_quote
                        delta = _int_or_none(bar.get("volume_delta"))
                        if delta is not None:
                            existing.volume_delta = delta
                        existing.data_source = "TICK_AGGREGATED"
                        saved += 1
                await db.commit()
                return saved
            except Exception as exc:
                try:
                    await db.rollback()
                except Exception:
                    pass
                if attempt == 0 and "database is locked" in str(exc).lower():
                    await asyncio.sleep(0.06)
                    continue
                logger.warning("tick_contract_bar_persist_failed", error=str(exc))
                return 0
    return 0


def _expected_session_minutes(now_utc: datetime) -> int:
    """Regular-session minutes elapsed today (IST), capped at the full session."""
    now_ist = to_utc(now_utc).astimezone(IST)
    open_dt = datetime.combine(now_ist.date(), _SESSION_OPEN_IST, tzinfo=IST)
    close_dt = datetime.combine(now_ist.date(), _SESSION_CLOSE_IST, tzinfo=IST)
    if now_ist <= open_dt:
        return 0
    elapsed = int((min(now_ist, close_dt) - open_dt).total_seconds() // 60)
    return max(0, min(_SESSION_MINUTES, elapsed))


async def get_recorder_health(db: AsyncSession, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """Recorder liveness + per-underlying completeness for today (E8).

    Consumed by the system health endpoint and the Telegram stall alert;
    also safe for the Telegram workstream to poll directly.
    """
    now = to_utc(now_utc or utc_now())
    settings = get_settings()
    market_open = is_nse_market_hours(now)
    expected = _expected_session_minutes(now)
    day_start_utc = to_utc(datetime.combine(now.astimezone(IST).date(), _SESSION_OPEN_IST, tzinfo=IST))
    session_end_utc = day_start_utc + timedelta(minutes=_SESSION_MINUTES)
    # Stall judgement only inside the tradable session (09:15-15:30 IST):
    # the post-close monitor buffer must not read as a stall (M7), and
    # analytics snapshots must not reset the stall clock (C3).
    in_trading_session = day_start_utc <= now < session_end_utc

    last_ts = await db.scalar(
        select(func.max(OptionChainSnapshot.snapshot_ts)).where(_recorder_snapshot_filter())
    )
    last_age = int((now - to_utc(last_ts)).total_seconds()) if last_ts is not None else None

    underlyings: list[dict[str, Any]] = []
    try:
        tracked = await resolve_tracked_underlyings(db)
    except Exception:
        tracked = _CORE_INDEX_UNDERLYINGS
    for u_name in tracked:
        u_last = await db.scalar(
            select(func.max(OptionChainSnapshot.snapshot_ts)).where(
                OptionChainSnapshot.underlying_name == u_name,
                _recorder_snapshot_filter(),
            )
        )
        recorded_today = int(
            await db.scalar(
                select(func.count(func.distinct(OptionChainSnapshot.snapshot_ts))).where(
                    OptionChainSnapshot.underlying_name == u_name,
                    OptionChainSnapshot.snapshot_ts >= day_start_utc,
                    OptionChainSnapshot.snapshot_ts < session_end_utc,
                    OptionChainSnapshot.snapshot_ts <= now,
                    _recorder_snapshot_filter(),
                )
            )
            or 0
        )
        gaps_today = int(
            await db.scalar(
                select(func.coalesce(func.sum(RecordingGap.missing_minutes), 0)).where(
                    RecordingGap.underlying_name == u_name,
                    RecordingGap.gap_start_ts >= day_start_utc,
                )
            )
            or 0
        )
        completeness = min(100.0, 100.0 * recorded_today / expected) if expected > 0 else None
        underlyings.append(
            {
                "underlying_name": u_name,
                "last_snapshot_ts": to_utc(u_last).isoformat() if u_last else None,
                "age_seconds": int((now - to_utc(u_last)).total_seconds()) if u_last else None,
                "recorded_minutes_today": recorded_today,
                "expected_minutes_today": expected,
                "completeness_pct": round(completeness, 2) if completeness is not None else None,
                "gap_minutes_today": gaps_today,
            }
        )

    from app.market_data.tick_store import get_tick_writer_stats

    stall_threshold = int(settings.recorder_stall_alert_seconds)
    stalled = bool(in_trading_session and (last_age is None or last_age > stall_threshold))
    low_completeness = [
        u["underlying_name"]
        for u in underlyings
        if u["completeness_pct"] is not None
        and expected >= 45  # only judge completeness after 10:00 IST
        and u["completeness_pct"] < float(settings.recorder_min_completeness_pct)
    ]
    return {
        "market_open": market_open,
        "in_trading_session": in_trading_session,
        "last_snapshot_ts": to_utc(last_ts).isoformat() if last_ts else None,
        "last_snapshot_age_seconds": last_age,
        "stall_threshold_seconds": stall_threshold,
        "stalled": stalled,
        "low_completeness_underlyings": low_completeness,
        "expected_minutes_today": expected,
        "underlyings": underlyings,
        "tick_writer": get_tick_writer_stats(),
        "checked_at_utc": now.isoformat(),
    }


async def check_recorder_stall(db: AsyncSession, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """Health check + deduped stall alert emission (E8). Fail-soft."""
    health = await get_recorder_health(db, now_utc=now_utc)
    health["alert_emitted"] = False
    if not health["in_trading_session"]:
        # After the 15:30 close, close out the day's evidence: record any
        # trailing gap between the last recorder bar and the close (C3).
        now_ist = to_utc(now_utc or utc_now()).astimezone(IST)
        if now_ist.time() >= _SESSION_CLOSE_IST:
            try:
                trailing = 0
                for u in health["underlyings"]:
                    trailing += await _record_trailing_gap_if_any(
                        db, underlying_name=u["underlying_name"], session_date=now_ist.date()
                    )
                if trailing:
                    async with acquire_sqlite_write_lock(db):
                        await db.commit()
                    health["trailing_gap_minutes_recorded"] = trailing
            except Exception as exc:
                logger.warning("recorder_trailing_gap_failed", error=str(exc))
                await db.rollback()
        return health
    reasons: list[str] = []
    if health["stalled"]:
        age = health["last_snapshot_age_seconds"]
        reasons.append(
            f"no chain snapshot for {age}s (threshold {health['stall_threshold_seconds']}s)"
            if age is not None
            else "no chain snapshot recorded yet this session"
        )
    if health["low_completeness_underlyings"]:
        reasons.append(
            "recording completeness below threshold for: "
            + ", ".join(health["low_completeness_underlyings"])
        )
    if not reasons:
        return health
    try:
        from app.core.config import UserRole
        from app.models.user import User
        from app.notifications.service import NotificationService, NotificationType

        now = to_utc(now_utc or utc_now())
        dedup_key = f"recorder_stall:{now.astimezone(IST).date().isoformat()}:{now.hour:02d}"
        recipients = (
            await db.scalars(
                select(User).where(User.role.in_([UserRole.ADMIN.value, UserRole.TRADER.value]))
            )
        ).all()
        svc = NotificationService()
        emitted = 0
        for user in recipients:
            event = await svc.emit(
                db,
                user_id=user.id,
                event_type=NotificationType.MARKET_DATA_STALE,
                title="History recorder stalled",
                message="; ".join(reasons),
                dedup_key=dedup_key,
                severity="CRITICAL",
                payload={"recorder_health": health},
            )
            if event is not None:
                emitted += 1
        async with acquire_sqlite_write_lock(db):
            await db.commit()
        health["alert_emitted"] = emitted > 0
        health["alert_reasons"] = reasons
    except Exception as exc:
        logger.warning("recorder_stall_alert_failed", error=str(exc))
        await db.rollback()
    return health


async def get_recorded_history_stats(db: AsyncSession) -> dict[str, Any]:
    """Summarize stored option chain history, Greeks history, and IVP sample maturity."""
    grouped = (
        await db.execute(
            select(
                OptionContractHistory.underlying_name,
                func.count(OptionContractHistory.id),
                func.min(OptionContractHistory.bar_ts),
                func.max(OptionContractHistory.bar_ts),
            ).group_by(OptionContractHistory.underlying_name)
        )
    ).all()
    items = []
    for u_name, cnt, min_ts, max_ts in grouped:
        inst = await resolve_spot_instrument(db, u_name)
        vol_samples = 0
        if inst is not None:
            vol_samples = int(
                await db.scalar(
                    select(func.count(VolatilitySnapshot.id)).where(
                        VolatilitySnapshot.instrument_id == inst.id,
                        VolatilitySnapshot.atm_iv.is_not(None),
                    )
                )
                or 0
            )
        items.append(
            {
                "underlying_name": u_name,
                "option_bars_count": int(cnt or 0),
                "first_bar_ts": min_ts.isoformat() if min_ts else None,
                "last_bar_ts": max_ts.isoformat() if max_ts else None,
                "iv_history_samples": vol_samples,
                "ivp_ready": vol_samples >= 20,
            }
        )
    latest_vol_ts = await db.scalar(
        select(VolatilitySnapshot.snapshot_ts).order_by(desc(VolatilitySnapshot.snapshot_ts)).limit(1)
    )
    total_chain_snaps = int(await db.scalar(select(func.count(OptionChainSnapshot.id))) or 0)
    total_greeks_snaps = int(await db.scalar(select(func.count(GreeksSnapshot.id))) or 0)
    total_gap_minutes = int(
        await db.scalar(select(func.coalesce(func.sum(RecordingGap.missing_minutes), 0))) or 0
    )
    return {
        "underlyings": items,
        "total_option_bars": sum(i["option_bars_count"] for i in items),
        "total_chain_snapshots": total_chain_snaps,
        "total_greeks_snapshots": total_greeks_snaps,
        "total_gap_minutes": total_gap_minutes,
        "latest_volatility_snapshot_ts": latest_vol_ts.isoformat() if latest_vol_ts else None,
        "ist_market_hours_now": is_nse_market_hours(),
    }


def session_lookback_start_utc(days: int = 30) -> datetime:
    return to_utc(datetime.combine((utc_now().astimezone(IST).date() - timedelta(days=days)), time(9, 15), tzinfo=IST))
