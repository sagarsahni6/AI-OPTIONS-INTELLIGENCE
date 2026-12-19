from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.brokers.base import BrokerAdapter
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.greeks.bsm import time_to_expiry_years
from app.models.analytics import GreeksSnapshot, VolatilitySnapshot
from app.models.market import Instrument, MarketCandle, OptionChainSnapshot, OptionContractHistory

logger = get_logger(__name__)

_CORE_INDEX_UNDERLYINGS: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "FINNIFTY")


def _floor_1m_utc(dt: datetime) -> datetime:
    dt_utc = to_utc(dt)
    return dt_utc.replace(second=0, microsecond=0)


def _floor_5m_utc(dt: datetime) -> datetime:
    dt_utc = to_utc(dt)
    return dt_utc.replace(minute=(dt_utc.minute // 5) * 5, second=0, microsecond=0)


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
                provenance=provenance,
            )
        )
        return True
    existing.high_price = max(existing.high_price, spot_px)
    existing.low_price = min(existing.low_price, spot_px)
    existing.close_price = spot_px
    return False


async def record_market_history_snapshot(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    underlyings: tuple[str, ...] | None = None,
    strike_radius: int = 8,
    timeframe: str = "1m",
    now_override_utc: datetime | None = None,
) -> dict[str, Any]:
    """Capture 1m option-chain snapshots, Greeks time-series, contract bars & volatility history."""
    analytics = AnalyticsService(broker)
    now = now_override_utc or utc_now()
    bar_ts = _floor_1m_utc(now) if timeframe == "1m" else _floor_5m_utc(now)
    bar_ts_5m = _floor_5m_utc(now)
    target_underlyings = await resolve_tracked_underlyings(db, explicit_underlyings=underlyings)

    contracts_saved = 0
    chains_saved = 0
    greeks_saved = 0
    candles_saved = 0
    recorded_underlyings: list[str] = []

    for sym in target_underlyings:
        u_name = sym.strip().upper()
        try:
            spot_inst = await analytics.market_svc.get_instrument(db, u_name)
            chain = await analytics.get_enriched_option_chain(db, u_name, include_term_structure=True)
            vol_ctx = await analytics.get_volatility(db, u_name, preloaded_chain=chain)
            spot_px = Decimal(str(chain["spot_price"]))
            exp_dt = datetime.fromisoformat(f"{chain['expiry_date']}T00:00:00").date()
            prov = str(chain.get("provenance") or "LIVE")

            # Persist minute-resolution spot candle + maintain aligned 5m replay candle
            if await _upsert_spot_candle(
                db,
                spot_inst_id=spot_inst.id,
                timeframe=timeframe,
                candle_ts=bar_ts,
                spot_px=spot_px,
                provenance=prov,
            ):
                candles_saved += 1
            if timeframe != "5m":
                await _upsert_spot_candle(
                    db,
                    spot_inst_id=spot_inst.id,
                    timeframe="5m",
                    candle_ts=bar_ts_5m,
                    spot_px=spot_px,
                    provenance=prov,
                )

            strikes = list(chain.get("strikes") or [])
            if not strikes:
                continue

            # Persist full 1-minute OptionChainSnapshot (bid/ask, OI, volume, IV, Greeks per strike)
            existing_chain_snap = await db.scalar(
                select(OptionChainSnapshot.id).where(
                    OptionChainSnapshot.underlying_name == u_name,
                    OptionChainSnapshot.expiry_date == exp_dt,
                    OptionChainSnapshot.snapshot_ts == bar_ts,
                )
            )
            if existing_chain_snap is None:
                db.add(
                    OptionChainSnapshot(
                        snapshot_ts=bar_ts,
                        underlying_instrument_id=spot_inst.id,
                        underlying_name=u_name,
                        expiry_date=exp_dt,
                        spot_price=spot_px,
                        atm_strike=Decimal(str(chain["atm_strike"])),
                        pcr_oi=Decimal(str(chain["pcr_oi"])) if chain.get("pcr_oi") is not None else None,
                        pcr_volume=Decimal(str(chain["pcr_volume"])) if chain.get("pcr_volume") is not None else None,
                        chain_payload={
                            "timeframe": timeframe,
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
                            "iv_percentile": vol_ctx.get("iv_percentile"),
                            "iv_rank": vol_ctx.get("iv_rank"),
                            "hv_20_pct": vol_ctx.get("hv_20_pct"),
                            "parkinson_hv_pct": vol_ctx.get("parkinson_hv_pct"),
                            "vrp_pct": vol_ctx.get("iv_hv_spread"),
                            "iv_history_status": vol_ctx.get("iv_history_status"),
                            "strikes": strikes,
                        },
                        provenance=prov,
                    )
                )
                chains_saved += 1

            atm_idx = int(chain.get("atm_index") or (len(strikes) // 2))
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
            t_exp_years = Decimal(str(round(time_to_expiry_years(exp_dt, as_of_utc=bar_ts), 6)))

            for row in slice_rows:
                strike_val = Decimal(str(row["strike_price"]))
                for opt_type in ("CE", "PE"):
                    leg = row.get(opt_type)
                    if not isinstance(leg, dict):
                        continue
                    t_sym = str(leg.get("trading_symbol") or "")
                    target_inst_id = inst_by_sym[t_sym].id if t_sym in inst_by_sym else spot_inst.id
                    ltp = Decimal(str(leg.get("ltp") or "0.05"))
                    bid = Decimal(str(leg["bid_price"])) if leg.get("bid_price") is not None else ltp
                    ask = Decimal(str(leg["ask_price"])) if leg.get("ask_price") is not None else ltp
                    iv_dec = (
                        Decimal(str(leg["implied_volatility"])) if leg.get("implied_volatility") is not None else None
                    )

                    exists = await db.scalar(
                        select(OptionContractHistory.id).where(
                            OptionContractHistory.underlying_name == u_name,
                            OptionContractHistory.expiry_date == exp_dt,
                            OptionContractHistory.strike_price == strike_val,
                            OptionContractHistory.option_type == opt_type,
                            OptionContractHistory.timeframe == timeframe,
                            OptionContractHistory.bar_ts == bar_ts,
                        )
                    )
                    if exists is None:
                        db.add(
                            OptionContractHistory(
                                bar_ts=bar_ts,
                                instrument_id=target_inst_id,
                                underlying_name=u_name,
                                expiry_date=exp_dt,
                                strike_price=strike_val,
                                option_type=opt_type,
                                timeframe=timeframe,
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

                    # Persist per-contract GreeksSnapshot in TimescaleDB hypertable
                    if target_inst_id != spot_inst.id:
                        exists_g = await db.scalar(
                            select(GreeksSnapshot.id).where(
                                GreeksSnapshot.instrument_id == target_inst_id,
                                GreeksSnapshot.snapshot_ts == bar_ts,
                            )
                        )
                        if exists_g is None:
                            db.add(
                                GreeksSnapshot(
                                    snapshot_ts=bar_ts,
                                    instrument_id=target_inst_id,
                                    spot_price=spot_px,
                                    implied_volatility=iv_dec,
                                    delta=Decimal(str(leg["delta"])) if leg.get("delta") is not None else None,
                                    gamma=Decimal(str(leg["gamma"])) if leg.get("gamma") is not None else None,
                                    theta=Decimal(str(leg["theta"])) if leg.get("theta") is not None else None,
                                    vega=Decimal(str(leg["vega"])) if leg.get("vega") is not None else None,
                                    rho=Decimal(str(leg["rho"])) if leg.get("rho") is not None else None,
                                    time_to_expiry_years=t_exp_years,
                                    pricing_model="BSM_EUROPEAN",
                                )
                            )
                            greeks_saved += 1

            recorded_underlyings.append(u_name)
        except Exception as exc:
            logger.warning("history_record_underlying_failed", underlying=u_name, error=str(exc))
            continue

    await db.commit()
    return {
        "bar_ts_utc": bar_ts.isoformat(),
        "timeframe": timeframe,
        "recorded_underlyings": recorded_underlyings,
        "chains_saved": chains_saved,
        "contracts_saved": contracts_saved,
        "greeks_saved": greeks_saved,
        "candles_saved": candles_saved,
    }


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
    return {
        "underlyings": items,
        "total_option_bars": sum(i["option_bars_count"] for i in items),
        "total_chain_snapshots": total_chain_snaps,
        "total_greeks_snapshots": total_greeks_snaps,
        "latest_volatility_snapshot_ts": latest_vol_ts.isoformat() if latest_vol_ts else None,
        "ist_market_hours_now": is_nse_market_hours(),
    }


def session_lookback_start_utc(days: int = 30) -> datetime:
    return to_utc(datetime.combine((utc_now().astimezone(IST).date() - timedelta(days=days)), time(9, 15), tzinfo=IST))
