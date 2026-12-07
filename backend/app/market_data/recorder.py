from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.brokers.base import BrokerAdapter
from app.core.logging import get_logger
from app.core.time_utils import IST, to_ist, to_utc, utc_now
from app.models.analytics import VolatilitySnapshot
from app.models.market import Instrument, MarketCandle, OptionContractHistory

logger = get_logger(__name__)


def _floor_5m_utc(dt: datetime) -> datetime:
    dt_utc = to_utc(dt)
    return dt_utc.replace(minute=(dt_utc.minute // 5) * 5, second=0, microsecond=0)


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
    now_ist = to_ist(now_utc or utc_now())
    if now_ist.weekday() >= 5:
        return False
    return time(9, 15) <= now_ist.time() <= time(15, 35)


async def record_market_history_snapshot(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    underlyings: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "FINNIFTY"),
    strike_radius: int = 6,
    now_override_utc: datetime | None = None,
) -> dict[str, Any]:
    """Capture 5m option-chain contract bars & volatility snapshots for replay & 252d IVP history."""
    analytics = AnalyticsService(broker)
    now = now_override_utc or utc_now()
    bar_ts = _floor_5m_utc(now)
    contracts_saved = 0
    candles_saved = 0
    recorded_underlyings: list[str] = []

    for sym in underlyings:
        u_name = sym.strip().upper()
        try:
            spot_inst = await analytics.market_svc.get_instrument(db, u_name)
            chain = await analytics.get_enriched_option_chain(db, u_name, include_term_structure=False)
            await analytics.get_volatility(db, u_name)
            spot_px = Decimal(str(chain["spot_price"]))
            exp_dt = datetime.fromisoformat(f"{chain['expiry_date']}T00:00:00").date()

            existing_candle = await db.scalar(
                select(MarketCandle.id).where(
                    MarketCandle.instrument_id == spot_inst.id,
                    MarketCandle.timeframe == "5m",
                    MarketCandle.candle_ts == bar_ts,
                )
            )
            if existing_candle is None:
                db.add(
                    MarketCandle(
                        candle_ts=bar_ts,
                        instrument_id=spot_inst.id,
                        timeframe="5m",
                        open_price=spot_px,
                        high_price=spot_px,
                        low_price=spot_px,
                        close_price=spot_px,
                        volume=0,
                        provenance=str(chain.get("provenance") or "LIVE"),
                    )
                )
                candles_saved += 1

            strikes = list(chain.get("strikes") or [])
            atm_idx = int(chain.get("atm_index") or 0)
            if not strikes:
                continue
            lo = max(0, atm_idx - strike_radius)
            hi = min(len(strikes), atm_idx + strike_radius + 1)
            slice_rows = strikes[lo:hi]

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

            for row in slice_rows:
                strike_val = Decimal(str(row["strike_price"]))
                for opt_type in ("CE", "PE"):
                    leg = row.get(opt_type)
                    if not isinstance(leg, dict):
                        continue
                    t_sym = str(leg.get("trading_symbol") or "")
                    target_inst_id = inst_by_sym[t_sym].id if t_sym in inst_by_sym else spot_inst.id
                    exists = await db.scalar(
                        select(OptionContractHistory.id).where(
                            OptionContractHistory.underlying_name == u_name,
                            OptionContractHistory.expiry_date == exp_dt,
                            OptionContractHistory.strike_price == strike_val,
                            OptionContractHistory.option_type == opt_type,
                            OptionContractHistory.bar_ts == bar_ts,
                        )
                    )
                    if exists is not None:
                        continue
                    ltp = Decimal(str(leg.get("ltp") or "0.05"))
                    bid = Decimal(str(leg["bid_price"])) if leg.get("bid_price") is not None else ltp
                    ask = Decimal(str(leg["ask_price"])) if leg.get("ask_price") is not None else ltp
                    iv_dec = Decimal(str(leg["implied_volatility"])) if leg.get("implied_volatility") else None
                    db.add(
                        OptionContractHistory(
                            bar_ts=bar_ts,
                            instrument_id=target_inst_id,
                            underlying_name=u_name,
                            expiry_date=exp_dt,
                            strike_price=strike_val,
                            option_type=opt_type,
                            timeframe="5m",
                            open_price=ltp,
                            high_price=ltp,
                            low_price=ltp,
                            close_price=ltp,
                            bid_price=bid,
                            ask_price=ask,
                            volume=int(leg.get("volume") or 0),
                            open_interest=int(leg.get("open_interest") or 0),
                            implied_volatility=iv_dec,
                            data_source="LIVE_STREAM_RECORDER",
                        )
                    )
                    contracts_saved += 1
            recorded_underlyings.append(u_name)
        except Exception as exc:
            logger.warning("history_record_underlying_failed", underlying=u_name, error=str(exc))
            continue

    await db.commit()
    return {
        "bar_ts_utc": bar_ts.isoformat(),
        "recorded_underlyings": recorded_underlyings,
        "contracts_saved": contracts_saved,
        "candles_saved": candles_saved,
    }


async def get_recorded_history_stats(db: AsyncSession) -> dict[str, Any]:
    """Summarize stored option chain history and IVP sample maturity across underlyings."""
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
    return {
        "underlyings": items,
        "total_option_bars": sum(i["option_bars_count"] for i in items),
        "latest_volatility_snapshot_ts": latest_vol_ts.isoformat() if latest_vol_ts else None,
        "ist_market_hours_now": is_nse_market_hours(),
    }


def session_lookback_start_utc(days: int = 30) -> datetime:
    return to_utc(datetime.combine((utc_now().astimezone(IST).date() - timedelta(days=days)), time(9, 15), tzinfo=IST))
