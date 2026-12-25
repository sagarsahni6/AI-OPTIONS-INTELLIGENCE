from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.sector import compute_sector_rotation_and_correlation
from app.brokers.base import BrokerAdapter
from app.core.cache import shared_cache
from app.core.config import get_settings
from app.core.locks import acquire_sqlite_write_lock, run_best_effort_sqlite_write
from app.core.logging import get_logger
from app.core.time_utils import IST, UTC, to_ist, to_utc, utc_now
from app.greeks.bsm import compute_option_greeks, time_to_expiry_years
from app.indicators.engine import (
    IndicatorBundle,
    calculate_indicators,
    compute_mtf_confluence,
    split_closed_and_forming_bars,
)
from app.market_data.ingestion.service import MarketDataService
from app.models.analytics import (
    GreeksSnapshot,
    IndicatorSnapshot,
    LiquiditySnapshot,
    RegimeSnapshot,
    VolatilitySnapshot,
)
from app.models.market import OptionChainSnapshot
from app.option_chain.analyzer import enrich_option_chain, score_contract_liquidity
from app.regimes.classifier import RegimeClassification, classify_market_regime
from app.volatility.metrics import (
    compute_expected_move,
    compute_historical_volatility,
    compute_iv_percentile_and_rank,
    compute_parkinson_volatility,
)

_CHAIN_BUILD_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}
_analytics_logger = get_logger(__name__)


def _get_chain_build_lock(cache_key: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), cache_key)
    lock = _CHAIN_BUILD_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _CHAIN_BUILD_LOCKS[key] = lock
    return lock


async def _commit_snapshot_safe(db: AsyncSession) -> None:
    """Commit analytics telemetry safely without rolling back or expiring caller ORM state."""
    snap_objs = [obj for obj in list(db.new) if isinstance(obj, OptionChainSnapshot)]
    if len(snap_objs) == 1 and len(db.new) == 1 and not db.dirty and not db.deleted:
        snap = snap_objs[0]
        db.expunge(snap)

        async def _persist_chain_snap(wdb: AsyncSession) -> bool:
            wdb.add(snap)
            return True

        await run_best_effort_sqlite_write(db, _persist_chain_snap, acquire_lock=False)
        return

    begin_nested = getattr(db, "begin_nested", None)
    if callable(begin_nested):
        try:
            async with begin_nested():
                await db.flush()
        except Exception:
            pass
        return

    try:
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


class AnalyticsService:
    """Facade combining market data ingestion with deterministic quantitative analytics."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.market_svc = MarketDataService(broker)

    async def get_indicators(
        self,
        db: AsyncSession,
        symbol: str,
        timeframe: str = "5m",
        limit: int = 120,
    ) -> tuple[str, IndicatorBundle]:
        closed_only = get_settings().enforce_closed_bars_for_signals
        fetch_limit = min(500, limit + 1) if closed_only else limit
        inst, candles = await self.market_svc.get_candles(db, symbol, timeframe=timeframe, limit=fetch_limit)
        inst_id = inst.id
        inst_symbol = inst.trading_symbol
        candles = await self.market_svc.attach_index_futures_proxy(db, inst, candles, timeframe)
        if closed_only and candles:
            closed_candles, forming_candle = split_closed_and_forming_bars(candles, timeframe=timeframe)
            if len(closed_candles) > limit:
                candles = closed_candles[-limit:] + ([forming_candle] if forming_candle is not None else [])
        bundle = calculate_indicators(candles, timeframe=timeframe, closed_bars_only=closed_only)
        if bundle.latest_ts_utc is not None:
            latest_ind = await db.scalar(
                select(IndicatorSnapshot)
                .where(IndicatorSnapshot.instrument_id == inst_id, IndicatorSnapshot.timeframe == timeframe)
                .order_by(desc(IndicatorSnapshot.snapshot_ts))
                .limit(1)
            )
            if latest_ind is None or (utc_now() - to_utc(latest_ind.snapshot_ts)) >= timedelta(seconds=60):
                ind_payload = {
                    "adx_14": str(bundle.adx_14) if bundle.adx_14 is not None else None,
                    "breakout_signal": bundle.breakout_signal,
                    "supertrend": str(bundle.supertrend) if bundle.supertrend is not None else None,
                    "supertrend_direction": bundle.supertrend_direction,
                    "cpr": bundle.cpr,
                    "orb": bundle.orb,
                    "volume_profile": bundle.volume_profile,
                    "vwap_cross_count_12": bundle.vwap_cross_count_12,
                    "choppiness_index": str(bundle.choppiness_index)
                    if bundle.choppiness_index is not None
                    else None,
                    "candle_body_ratio": str(bundle.candle_body_ratio)
                    if bundle.candle_body_ratio is not None
                    else None,
                }

                async def _write_ind(wdb: AsyncSession) -> bool:
                    wdb.add(
                        IndicatorSnapshot(
                            snapshot_ts=bundle.latest_ts_utc,
                            instrument_id=inst_id,
                            timeframe=timeframe,
                            ema_9=bundle.ema_9,
                            ema_20=bundle.ema_20,
                            ema_50=bundle.ema_50,
                            vwap=bundle.vwap,
                            rsi_14=bundle.rsi_14,
                            macd=bundle.macd,
                            macd_signal=bundle.macd_signal,
                            atr_14=bundle.atr_14,
                            bb_upper=bundle.bb_upper,
                            bb_middle=bundle.bb_middle,
                            bb_lower=bundle.bb_lower,
                            extra_indicators=ind_payload,
                        )
                    )
                    return True

                await run_best_effort_sqlite_write(db, _write_ind)
        return inst_symbol, bundle

    async def get_enriched_option_chain(
        self,
        db: AsyncSession,
        underlying: str,
        expiry_date: date | None = None,
        *,
        include_term_structure: bool = True,
        max_quote_strikes: int | None = None,
    ) -> dict[str, Any]:
        u_key = underlying.strip().upper()
        exp_key = expiry_date.isoformat() if expiry_date else "nearest"
        width_suffix = f":w{int(max_quote_strikes)}" if max_quote_strikes is not None else ""
        cache_key = f"chain:{u_key}:{exp_key}:{int(include_term_structure)}{width_suffix}"
        cached = await shared_cache.get_json(cache_key)
        if isinstance(cached, dict) and cached.get("strikes") and cached.get("provenance") != "STALE":
            return cached

        async with _get_chain_build_lock(cache_key):
            cached = await shared_cache.get_json(cache_key)
            if isinstance(cached, dict) and cached.get("strikes") and cached.get("provenance") != "STALE":
                return cached
            return await self._build_enriched_option_chain(
                db,
                underlying=underlying,
                expiry_date=expiry_date,
                include_term_structure=include_term_structure,
                max_quote_strikes=max_quote_strikes,
                cache_key=cache_key,
            )

    async def _build_enriched_option_chain(
        self,
        db: AsyncSession,
        *,
        underlying: str,
        expiry_date: date | None,
        include_term_structure: bool,
        max_quote_strikes: int | None = None,
        cache_key: str,
    ) -> dict[str, Any]:

        raw = await self.market_svc.get_option_chain_raw(
            db,
            underlying,
            expiry_date=expiry_date,
            max_quote_strikes=max_quote_strikes,
        )
        u_name = raw["underlying_name"]
        target_exp: date = raw["expiry_date"]

        # Load today's session-opening snapshot (fallback to earliest recorded) to compute ΔOI
        session_start_utc = datetime.combine(to_ist(utc_now()).date(), time(9, 0), tzinfo=IST).astimezone(UTC)
        # Load today's session-opening snapshot (or yesterday's late close snapshot) to compute ΔOI accurately
        today_ist = to_ist(utc_now()).date()
        session_start_utc = datetime.combine(today_ist, time(9, 0), tzinfo=IST).astimezone(UTC)
        prev_snap = await db.scalar(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == u_name,
                OptionChainSnapshot.expiry_date == target_exp,
                OptionChainSnapshot.snapshot_ts >= session_start_utc,
            )
            .order_by(OptionChainSnapshot.snapshot_ts.asc())
            .limit(1)
        )
        if prev_snap is None:
            prev_day_floor_utc = datetime.combine(today_ist - timedelta(days=4), time(9, 0), tzinfo=IST).astimezone(UTC)
            prev_snap = await db.scalar(
                select(OptionChainSnapshot)
                .where(
                    OptionChainSnapshot.underlying_name == u_name,
                    OptionChainSnapshot.expiry_date == target_exp,
                    OptionChainSnapshot.snapshot_ts < session_start_utc,
                    OptionChainSnapshot.snapshot_ts >= prev_day_floor_utc,
                )
                .order_by(OptionChainSnapshot.snapshot_ts.asc())
                .order_by(desc(OptionChainSnapshot.snapshot_ts))
                .limit(1)
            )
        prev_oi_map: dict[str, int] = {}
        if prev_snap and isinstance(prev_snap.chain_payload, dict):
            for row in prev_snap.chain_payload.get("strikes") or []:
                for opt_type in ("CE", "PE"):
                    leg = row.get(opt_type)
                    if isinstance(leg, dict) and leg.get("trading_symbol") and leg.get("open_interest") is not None:
                        prev_oi_map[str(leg["trading_symbol"])] = int(leg["open_interest"])

        # Rolling 2-15 minute snapshot for real-time OI unwinding velocity (detects fresh short-covering)
        now = utc_now()
        recent_snap = await db.scalar(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == u_name,
                OptionChainSnapshot.expiry_date == target_exp,
                OptionChainSnapshot.snapshot_ts <= now - timedelta(minutes=2),
                OptionChainSnapshot.snapshot_ts >= now - timedelta(minutes=15),
            )
            .order_by(desc(OptionChainSnapshot.snapshot_ts))
            .limit(1)
        )
        rolling_oi_map: dict[str, int] = {}
        if recent_snap and isinstance(recent_snap.chain_payload, dict):
            for row in recent_snap.chain_payload.get("strikes") or []:
                for opt_type in ("CE", "PE"):
                    leg = row.get(opt_type)
                    if isinstance(leg, dict) and leg.get("trading_symbol") and leg.get("open_interest") is not None:
                        rolling_oi_map[str(leg["trading_symbol"])] = int(leg["open_interest"])

        next_atm_iv: Decimal | None = None
        avail_expiries = raw.get("available_expiries") or []
        if include_term_structure and len(avail_expiries) > 1 and target_exp in avail_expiries:
            idx = avail_expiries.index(target_exp)
            if idx + 1 < len(avail_expiries):
                try:
                    # Term-structure only uses next-expiry ATM IV, so quote only ATM±5 strikes (1 batch call).
                    next_raw = await self.market_svc.get_option_chain_raw(
                        db,
                        underlying,
                        expiry_date=avail_expiries[idx + 1],
                        max_quote_strikes=11,
                    )
                    next_enriched = enrich_option_chain(next_raw)
                    if next_enriched.get("atm_iv") is not None:
                        next_atm_iv = Decimal(str(next_enriched["atm_iv"]))
                except Exception as exc:
                    _analytics_logger.warning(
                        "option_chain_term_structure_skipped",
                        underlying=u_name,
                        error=str(exc),
                    )

        enriched = enrich_option_chain(
            raw,
            prev_oi_map=prev_oi_map or None,
            rolling_oi_map=rolling_oi_map or None,
            next_expiry_atm_iv=next_atm_iv,
        )

        # Persist throttled OptionChainSnapshot (max once per 60s) so session ΔOI history builds organically
        latest_snap = await db.scalar(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == u_name,
                OptionChainSnapshot.expiry_date == target_exp,
            )
            .order_by(desc(OptionChainSnapshot.snapshot_ts))
            .limit(1)
        )
        now = utc_now()
        if latest_snap is None or (now - to_utc(latest_snap.snapshot_ts)) >= timedelta(seconds=60):
            spot_inst = await self.market_svc.get_instrument(db, u_name)
            # Floor to the minute (audit C3): an unfloored analytics
            # snapshot coexists with the recorder's bar for the same minute
            # and defeats gap/stall detection; floored, it collides with
            # the recorder row and dedupes instead. build_started_ts stays
            # NULL so recorder-health queries can tell writers apart.
            floored_ts = now.replace(second=0, microsecond=0)
            async with acquire_sqlite_write_lock(db):
                db.add(
                    OptionChainSnapshot(
                        snapshot_ts=floored_ts,
                        underlying_instrument_id=spot_inst.id,
                        underlying_name=u_name,
                        expiry_date=target_exp,
                        spot_price=Decimal(enriched["spot_price"]),
                        atm_strike=Decimal(enriched["atm_strike"]),
                        pcr_oi=Decimal(enriched["pcr_oi"]) if enriched.get("pcr_oi") else None,
                        pcr_volume=Decimal(enriched["pcr_volume"]) if enriched.get("pcr_volume") else None,
                        chain_payload={
                            "writer": "ANALYTICS_ON_DEMAND",
                            "atm_iv": enriched.get("atm_iv"),
                            "iv_skew_25d": enriched.get("iv_skew_25d"),
                            "iv_term_spread": enriched.get("iv_term_spread"),
                            "pcr_oi": enriched.get("pcr_oi"),
                            "pcr_volume": enriched.get("pcr_volume"),
                            "total_net_gex": enriched.get("total_net_gex"),
                            "gamma_flip_strike": enriched.get("gamma_flip_strike"),
                            "oi_resistance_strike": enriched.get("oi_resistance_strike"),
                            "oi_support_strike": enriched.get("oi_support_strike"),
                            "oi_resistance_walls": enriched.get("oi_resistance_walls"),
                            "oi_support_walls": enriched.get("oi_support_walls"),
                            "wall_headroom": enriched.get("wall_headroom"),
                            "expected_move_points": enriched.get("expected_move_points"),
                            "strikes": json.loads(json.dumps(enriched["strikes"], default=str)),
                        },
                        provenance=enriched["provenance"],
                    )
                )
                await _commit_snapshot_safe(db)

        if enriched.get("provenance") != "STALE":
            await shared_cache.set_json(cache_key, enriched, ttl_seconds=45)
        else:
            await shared_cache.delete(cache_key)
        return enriched

    async def get_greeks(
        self,
        db: AsyncSession,
        underlying: str,
        expiry_date: date | None = None,
        strike_price: Decimal | None = None,
    ) -> dict[str, Any]:
        chain = await self.get_enriched_option_chain(db, underlying, expiry_date=expiry_date)
        rows = chain["strikes"]
        if strike_price is not None:
            rows = [r for r in rows if Decimal(r["strike_price"]) == strike_price]
        return {
            "underlying_name": chain["underlying_name"],
            "expiry_date": chain["expiry_date"],
            "spot_price": chain["spot_price"],
            "atm_strike": chain["atm_strike"],
            "pricing_model": "BSM_EUROPEAN",
            "strikes": rows,
        }

    async def get_volatility(
        self,
        db: AsyncSession,
        underlying: str,
        expiry_date: date | None = None,
        *,
        preloaded_daily_candles: tuple[Any, list[Any]] | None = None,
        preloaded_chain: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if preloaded_daily_candles is not None:
            inst, candles = preloaded_daily_candles
        else:
            inst, candles = await self.market_svc.get_candles(db, underlying, timeframe="1D", limit=60)
        hv_20 = compute_historical_volatility(candles, window=20)
        parkinson_hv = compute_parkinson_volatility(candles, window=20)
        chain = preloaded_chain or await self.get_enriched_option_chain(db, underlying, expiry_date=expiry_date)
        atm_iv = Decimal(chain["atm_iv"]) if chain.get("atm_iv") is not None else None
        exp_dt = date.fromisoformat(chain["expiry_date"])
        t_years = time_to_expiry_years(exp_dt)
        exp_pts, exp_pct = compute_expected_move(
            spot_price=Decimal(chain["spot_price"]),
            atm_iv_pct=atm_iv,
            time_to_expiry_years=t_years,
        )
        # Query persisted historical ATM IV observations (oldest -> newest) for real IV Percentile & IV Rank
        hist_rows = (
            await db.scalars(
                select(VolatilitySnapshot.atm_iv)
                .where(
                    VolatilitySnapshot.instrument_id == inst.id,
                    VolatilitySnapshot.atm_iv.is_not(None),
                )
                .order_by(desc(VolatilitySnapshot.snapshot_ts))
                .limit(252)
            )
        ).all()
        historical_ivs = [float(v) for v in reversed(hist_rows) if v is not None]
        ivp, ivr, iv_hist_status = compute_iv_percentile_and_rank(
            float(atm_iv) if atm_iv is not None else 0.0,
            historical_ivs,
        )
        iv_hv_spread = (
            (atm_iv - hv_20).quantize(Decimal("0.01")) if (atm_iv is not None and hv_20 is not None) else None
        )
        next_iv = Decimal(str(chain["next_expiry_atm_iv"])) if chain.get("next_expiry_atm_iv") is not None else None
        term_slope = Decimal(str(chain["iv_term_spread"])) if chain.get("iv_term_spread") is not None else None
        skew_25d = Decimal(str(chain["iv_skew_25d"])) if chain.get("iv_skew_25d") is not None else None

        call_25_best: tuple[float, Decimal] | None = None
        put_25_best: tuple[float, Decimal] | None = None
        for s_row in chain.get("strikes") or []:
            for opt_t in ("CE", "PE"):
                leg = s_row.get(opt_t)
                # The analyzer emits "iv" (audit M9: reading only the long
                # key left 25-delta IVs permanently NULL). VALID-IV only.
                leg_iv = leg.get("iv") if isinstance(leg, dict) else None
                if leg_iv is None and isinstance(leg, dict):
                    leg_iv = leg.get("implied_volatility")
                if (
                    not isinstance(leg, dict)
                    or leg_iv is None
                    or leg.get("delta") is None
                    or leg.get("iv_status") not in (None, "VALID")
                ):
                    continue
                iv_v = Decimal(str(leg_iv))
                d_v = float(leg["delta"])
                if opt_t == "CE" and 0.05 < d_v < 0.90:
                    dist = abs(d_v - 0.25)
                    if call_25_best is None or dist < call_25_best[0]:
                        call_25_best = (dist, iv_v)
                elif opt_t == "PE" and -0.90 < d_v < -0.05:
                    dist = abs(abs(d_v) - 0.25)
                    if put_25_best is None or dist < put_25_best[0]:
                        put_25_best = (dist, iv_v)
        call_25d_iv = call_25_best[1] if call_25_best else None
        put_25d_iv = put_25_best[1] if put_25_best else None

        # Persist at most 1 VolatilitySnapshot per IST trading day so intraday polls don't inflate IVP/IVR history
        now = utc_now()
        today_ist = to_ist(now).date()
        day_start_utc = datetime.combine(today_ist, time(0, 0), tzinfo=IST).astimezone(UTC)
        inst_id = inst.id
        vol_payload = {"iv_history_status": iv_hist_status, "history_samples": len(historical_ivs)}

        async def _write_vol(wdb: AsyncSession) -> bool:
            existing_today = await wdb.scalar(
                select(VolatilitySnapshot)
                .where(
                    VolatilitySnapshot.instrument_id == inst_id,
                    VolatilitySnapshot.snapshot_ts >= day_start_utc,
                )
                .order_by(desc(VolatilitySnapshot.snapshot_ts))
                .limit(1)
            )
            if existing_today is None:
                wdb.add(
                    VolatilitySnapshot(
                        instrument_id=inst_id,
                        snapshot_ts=now,
                        atm_iv=atm_iv,
                        iv_percentile=ivp,
                        iv_rank=ivr,
                        near_expiry_iv=atm_iv,
                        next_expiry_iv=next_iv,
                        term_structure_slope=term_slope,
                        iv_skew_25d=skew_25d,
                        call_25d_iv=call_25d_iv,
                        put_25d_iv=put_25d_iv,
                        hv_20=hv_20,
                        expected_move_points=exp_pts,
                        expected_move_pct=exp_pct,
                        payload=vol_payload,
                    )
                )
            else:
                existing_today.snapshot_ts = now
                existing_today.atm_iv = atm_iv
                existing_today.iv_percentile = ivp
                existing_today.iv_rank = ivr
                existing_today.near_expiry_iv = atm_iv
                existing_today.next_expiry_iv = next_iv
                existing_today.term_structure_slope = term_slope
                existing_today.iv_skew_25d = skew_25d
                existing_today.call_25d_iv = call_25d_iv
                existing_today.put_25d_iv = put_25d_iv
                existing_today.hv_20 = hv_20
                existing_today.expected_move_points = exp_pts
                existing_today.expected_move_pct = exp_pct
                existing_today.payload = vol_payload
            return True

        await run_best_effort_sqlite_write(db, _write_vol)

        return {
            "underlying_name": chain["underlying_name"],
            "expiry_date": chain["expiry_date"],
            "spot_price": chain["spot_price"],
            "atm_iv_pct": str(atm_iv) if atm_iv is not None else None,
            "near_expiry_iv_pct": str(atm_iv) if atm_iv is not None else None,
            "next_expiry_iv_pct": str(next_iv) if next_iv is not None else None,
            "term_structure_slope": str(term_slope) if term_slope is not None else None,
            "iv_skew_25d": str(skew_25d) if skew_25d is not None else None,
            "call_25d_iv_pct": str(call_25d_iv) if call_25d_iv is not None else None,
            "put_25d_iv_pct": str(put_25d_iv) if put_25d_iv is not None else None,
            "hv_20_pct": str(hv_20) if hv_20 is not None else None,
            "parkinson_hv_pct": str(parkinson_hv) if parkinson_hv is not None else None,
            "iv_hv_spread": str(iv_hv_spread) if iv_hv_spread is not None else None,
            "iv_percentile": str(ivp) if ivp is not None else None,
            "iv_rank": str(ivr) if ivr is not None else None,
            "iv_history_status": iv_hist_status,
            "iv_history_samples": len(historical_ivs),
            "expected_move_points": str(exp_pts) if exp_pts is not None else None,
            "expected_move_pct": str(exp_pct) if exp_pct is not None else None,
            "provenance": chain["provenance"],
        }

    async def get_volatility_history(
        self,
        db: AsyncSession,
        underlying: str,
        *,
        days: int = 30,
    ) -> dict[str, Any]:
        """Return historical IVR/IVP, term structure & 25D skew time-series plus Greeks count."""
        from sqlalchemy import func

        inst = await self.market_svc.get_instrument(db, underlying)
        since = utc_now() - timedelta(days=max(1, min(365, int(days))))
        rows = (
            await db.scalars(
                select(VolatilitySnapshot)
                .where(
                    VolatilitySnapshot.instrument_id == inst.id,
                    VolatilitySnapshot.snapshot_ts >= since,
                )
                .order_by(VolatilitySnapshot.snapshot_ts.asc())
            )
        ).all()
        greeks_cnt = int(
            await db.scalar(
                select(func.count(GreeksSnapshot.id)).where(GreeksSnapshot.snapshot_ts >= since)
            )
            or 0
        )
        return {
            "underlying_name": inst.underlying_name,
            "days": days,
            "samples": len(rows),
            "greeks_snapshots_count": greeks_cnt,
            "series": [
                {
                    "snapshot_ts": to_utc(r.snapshot_ts).isoformat(),
                    "atm_iv": str(r.atm_iv) if r.atm_iv is not None else None,
                    "iv_percentile": str(r.iv_percentile) if r.iv_percentile is not None else None,
                    "iv_rank": str(r.iv_rank) if r.iv_rank is not None else None,
                    "hv_20": str(r.hv_20) if r.hv_20 is not None else None,
                    "near_expiry_iv": str(r.near_expiry_iv) if r.near_expiry_iv is not None else None,
                    "next_expiry_iv": str(r.next_expiry_iv) if r.next_expiry_iv is not None else None,
                    "term_structure_slope": str(r.term_structure_slope) if r.term_structure_slope is not None else None,
                    "iv_skew_25d": str(r.iv_skew_25d) if r.iv_skew_25d is not None else None,
                    "call_25d_iv": str(r.call_25d_iv) if r.call_25d_iv is not None else None,
                    "put_25d_iv": str(r.put_25d_iv) if r.put_25d_iv is not None else None,
                }
                for r in rows
            ],
        }

    async def get_market_regime(
        self,
        db: AsyncSession,
        symbol: str,
        timeframe: str = "5m",
        *,
        preloaded_bundles: dict[str, tuple[Any, list[Any], IndicatorBundle]] | None = None,
    ) -> tuple[RegimeClassification, IndicatorBundle]:
        if preloaded_bundles and timeframe in preloaded_bundles:
            inst, candles, indicators = preloaded_bundles[timeframe]
        else:
            inst, candles = await self.market_svc.get_candles(db, symbol, timeframe=timeframe, limit=100)
            candles = await self.market_svc.attach_index_futures_proxy(db, inst, candles, timeframe)
            indicators = calculate_indicators(
                candles,
                timeframe=timeframe,
                closed_bars_only=get_settings().enforce_closed_bars_for_signals,
            )
        hv_20 = compute_historical_volatility(candles, window=20, timeframe=timeframe)

        higher_tf_ind: IndicatorBundle | None = None
        secondary_htf_ind: IndicatorBundle | None = None
        closed_only = get_settings().enforce_closed_bars_for_signals
        if timeframe in {"1m", "3m", "5m"}:
            if preloaded_bundles and "15m" in preloaded_bundles:
                higher_tf_ind = preloaded_bundles["15m"][2]
            else:
                _, htf_candles = await self.market_svc.get_candles(db, symbol, timeframe="15m", limit=80)
                htf_candles = await self.market_svc.attach_index_futures_proxy(db, inst, htf_candles, "15m")
                higher_tf_ind = calculate_indicators(htf_candles, timeframe="15m", closed_bars_only=closed_only)
            if preloaded_bundles and "60m" in preloaded_bundles:
                secondary_htf_ind = preloaded_bundles["60m"][2]
            else:
                _, htf60_candles = await self.market_svc.get_candles(db, symbol, timeframe="60m", limit=60)
                htf60_candles = await self.market_svc.attach_index_futures_proxy(db, inst, htf60_candles, "60m")
                secondary_htf_ind = calculate_indicators(
                    htf60_candles, timeframe="60m", closed_bars_only=closed_only
                )
        elif timeframe in {"15m", "30m"}:
            if preloaded_bundles and "60m" in preloaded_bundles:
                higher_tf_ind = preloaded_bundles["60m"][2]
            else:
                _, htf60_candles = await self.market_svc.get_candles(db, symbol, timeframe="60m", limit=60)
                htf60_candles = await self.market_svc.attach_index_futures_proxy(db, inst, htf60_candles, "60m")
                higher_tf_ind = calculate_indicators(htf60_candles, timeframe="60m", closed_bars_only=closed_only)

        regime = classify_market_regime(
            indicators,
            hv_20_pct=hv_20,
            higher_tf_indicators=higher_tf_ind,
            secondary_htf_indicators=secondary_htf_ind,
        )
        inst_id = inst.id
        latest_reg = await db.scalar(
            select(RegimeSnapshot)
            .where(RegimeSnapshot.instrument_id == inst_id, RegimeSnapshot.timeframe == timeframe)
            .order_by(desc(RegimeSnapshot.snapshot_ts))
            .limit(1)
        )
        if latest_reg is None or (utc_now() - to_utc(latest_reg.snapshot_ts)) >= timedelta(seconds=60):
            reg_evidence = {
                "supporting": regime.supporting_evidence,
                "invalidating": regime.invalidating_conditions,
            }

            async def _write_reg(wdb: AsyncSession) -> bool:
                wdb.add(
                    RegimeSnapshot(
                        instrument_id=inst_id,
                        snapshot_ts=utc_now(),
                        timeframe=timeframe,
                        regime=regime.regime,
                        bias=regime.bias,
                        trend_strength=regime.trend_strength,
                        volatility_regime=regime.volatility_regime,
                        evidence=reg_evidence,
                    )
                )
                return True

            await run_best_effort_sqlite_write(db, _write_reg)
        return regime, indicators

    async def get_liquidity(self, db: AsyncSession, symbol: str) -> dict[str, Any]:
        inst = await self.market_svc.get_instrument(db, symbol)
        inst_id = inst.id
        inst_symbol = inst.trading_symbol
        quote = await self.market_svc.get_quote_for_symbol(db, inst_symbol)
        bid = Decimal(str(quote["bid_price"])) if quote.get("bid_price") is not None else None
        ask = Decimal(str(quote["ask_price"])) if quote.get("ask_price") is not None else None
        score, warnings = score_contract_liquidity(
            bid_price=bid,
            ask_price=ask,
            volume=int(quote.get("volume") or 0),
            open_interest=int(quote.get("open_interest") or 0),
        )
        is_liquid = score >= Decimal("50.0") and not any("CROSS" in w or "ZERO" in w for w in warnings)
        latest_liq = await db.scalar(
            select(LiquiditySnapshot)
            .where(LiquiditySnapshot.instrument_id == inst_id)
            .order_by(desc(LiquiditySnapshot.snapshot_ts))
            .limit(1)
        )
        if latest_liq is None or (utc_now() - to_utc(latest_liq.snapshot_ts)) >= timedelta(seconds=60):
            sp_pts = Decimal(str(quote["spread_points"])) if quote.get("spread_points") else None
            sp_pct = Decimal(str(quote["spread_pct"])) if quote.get("spread_pct") else None

            async def _write_liq(wdb: AsyncSession) -> bool:
                wdb.add(
                    LiquiditySnapshot(
                        instrument_id=inst_id,
                        snapshot_ts=utc_now(),
                        spread_points=sp_pts,
                        spread_pct=sp_pct,
                        liquidity_score=score,
                        is_liquid=is_liquid,
                        metrics_payload={"warnings": warnings},
                    )
                )
                return True

            await run_best_effort_sqlite_write(db, _write_liq)
        return {
            "trading_symbol": inst_symbol,
            "liquidity_score": str(score),
            "is_liquid": is_liquid,
            "spread_points": str(quote["spread_points"]) if quote.get("spread_points") is not None else None,
            "spread_pct": str(quote["spread_pct"]) if quote.get("spread_pct") is not None else None,
            "volume": quote.get("volume", 0),
            "open_interest": quote.get("open_interest"),
            "order_flow": quote.get("order_flow"),
            "warnings": warnings,
            "provenance": quote["provenance"],
        }

    async def get_mtf_confluence(
        self,
        db: AsyncSession,
        symbol: str,
        *,
        preloaded_bundles: dict[str, tuple[Any, list[Any], IndicatorBundle]] | None = None,
    ) -> dict[str, Any]:
        adapter = getattr(self.market_svc.broker, "adapter_name", "mock")
        cache_key = f"analytics:mtf:{adapter}:{symbol.strip().upper()}"
        cached = await shared_cache.get_json(cache_key)
        if isinstance(cached, dict) and "alignment_score" in cached:
            return cached

        bundles: dict[str, IndicatorBundle] = {}
        inst_sym = symbol.upper()
        for tf in ("5m", "15m", "60m", "1D"):
            if preloaded_bundles and tf in preloaded_bundles:
                inst_obj, _bars, ind_b = preloaded_bundles[tf]
                inst_sym = getattr(inst_obj, "trading_symbol", inst_sym)
                bundles[tf] = ind_b
                continue
            try:
                inst, candles = await self.market_svc.get_candles(db, symbol, timeframe=tf, limit=80)
                inst_sym = inst.trading_symbol
                bundles[tf] = calculate_indicators(
                    candles,
                    timeframe=tf,
                    closed_bars_only=get_settings().enforce_closed_bars_for_signals,
                )
            except Exception as exc:
                get_logger(__name__).debug("mtf_timeframe_fetch_skipped", symbol=symbol, timeframe=tf, error=str(exc))
                continue
        confluence = compute_mtf_confluence(bundles)
        payload = {
            "symbol": inst_sym,
            **confluence,
        }
        await shared_cache.set_json(cache_key, payload, ttl_seconds=20)
        return payload

    async def build_symbol_context(
        self,
        db: AsyncSession,
        underlying: str,
        timeframe: str = "5m",
    ) -> dict[str, Any]:
        """Fetch and compute indicators, MTF, regime, option chain, volatility, and spot quote once."""
        u_name = underlying.strip().upper()
        tfs = tuple(dict.fromkeys([timeframe, "5m", "15m", "60m", "1D"]))
        preloaded: dict[str, tuple[Any, list[Any], IndicatorBundle]] = {}
        for tf in tfs:
            try:
                lim = 100 if tf == timeframe else (60 if tf in {"60m", "1D"} else 80)
                inst, candles = await self.market_svc.get_candles(db, u_name, timeframe=tf, limit=lim)
                if tf != "1D":
                    candles = await self.market_svc.attach_index_futures_proxy(db, inst, candles, tf)
                preloaded[tf] = (
                    inst,
                    candles,
                    calculate_indicators(
                        candles,
                        timeframe=tf,
                        closed_bars_only=get_settings().enforce_closed_bars_for_signals,
                    ),
                )
            except Exception as exc:
                _analytics_logger.debug("symbol_context_tf_skipped", symbol=u_name, tf=tf, error=str(exc))

        chain = await self.get_enriched_option_chain(db, u_name)
        regime, indicators = await self.get_market_regime(db, u_name, timeframe=timeframe, preloaded_bundles=preloaded)
        daily_pair = (preloaded["1D"][0], preloaded["1D"][1]) if "1D" in preloaded else None
        vol = await self.get_volatility(
            db,
            u_name,
            preloaded_daily_candles=daily_pair,
            preloaded_chain=chain,
        )
        mtf = await self.get_mtf_confluence(db, u_name, preloaded_bundles=preloaded)
        spot_inst = await self.market_svc.get_instrument(db, u_name)
        spot_quote = await self.market_svc.get_quote_for_symbol(db, spot_inst.trading_symbol)
        return {
            "underlying_name": u_name,
            "timeframe": timeframe,
            "spot_inst": spot_inst,
            "spot_quote": spot_quote,
            "indicators": indicators,
            "regime": regime,
            "chain": chain,
            "volatility": vol,
            "mtf": mtf,
        }

    async def get_sector_correlation(self, db: AsyncSession) -> dict[str, Any]:
        cache_key = "analytics:sector_correlation"
        cached = await shared_cache.get_json(cache_key)
        if isinstance(cached, dict) and cached.get("sectors"):
            return cached
        res = await compute_sector_rotation_and_correlation(db, self.market_svc.broker)
        await shared_cache.set_json(cache_key, res, ttl_seconds=45)
        return res

    @staticmethod
    def calculate_single_contract_greeks(
        *,
        spot: Decimal,
        strike: Decimal,
        expiry_date: date,
        option_type: str,
        market_price: Decimal | None = None,
    ) -> dict[str, Any]:
        res = compute_option_greeks(
            spot_price=spot,
            strike_price=strike,
            expiry_date=expiry_date,
            option_type=option_type,
            market_price=market_price,
        )
        return {
            "theoretical_price": str(res.theoretical_price),
            "delta": str(res.delta),
            "gamma": str(res.gamma),
            "theta_per_day": str(res.theta_per_day),
            "vega_per_1pct": str(res.vega_per_1pct),
            "rho_per_1pct": str(res.rho_per_1pct),
            "implied_volatility": str(res.implied_volatility) if res.implied_volatility is not None else None,
            "iv_status": res.iv_status,
            "pricing_model": res.pricing_model,
            "assumptions_note": res.assumptions_note,
        }
