"""VRP (IV - Realized Vol) multi-expiry / strike-bucket dashboard & SVI summary service."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.brokers.base import BrokerAdapter
from app.core.config import get_settings
from app.greeks.bsm import time_to_expiry_years
from app.models.analytics import VolatilitySnapshot
from app.risk.profit_gates import evaluate_iv_regime_gate
from app.volatility.metrics import compute_historical_volatility, compute_iv_percentile_and_rank
from app.volatility.svi import fit_svi_surface


def _strike_bucket_label(strike: float, spot: float) -> str:
    if spot <= 0:
        return "ATM"
    moneyness_pct = ((strike - spot) / spot) * 100.0
    if moneyness_pct <= -2.0:
        return "DEEP_OTM_PUT"
    if moneyness_pct < -0.5:
        return "OTM_PUT"
    if moneyness_pct <= 0.5:
        return "ATM"
    if moneyness_pct < 2.0:
        return "OTM_CALL"
    return "DEEP_OTM_CALL"


async def build_vrp_and_svi_dashboard(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    underlying: str = "NIFTY",
    expiry_date: date | None = None,
) -> dict[str, Any]:
    """Compute real IVP/IVR, VRP by expiry and strike bucket, SVI wing mispricings, and Phase 4 gating state."""
    analytics = AnalyticsService(broker)
    u_key = underlying.strip().upper()
    inst, candles = await analytics.market_svc.get_candles(db, u_key, timeframe="1D", limit=60)
    hv_20 = compute_historical_volatility(candles, window=20)
    hv_val = float(hv_20) if hv_20 is not None else None

    primary_chain = await analytics.get_enriched_option_chain(db, u_key, expiry_date=expiry_date)
    spot = float(primary_chain.get("synthetic_forward_price") or primary_chain.get("spot_price") or 0.0)
    avail_expiries = list(primary_chain.get("available_expiries") or [primary_chain["expiry_date"]])[:3]

    # Historical IV series for real IVP/IVR (from recorded VolatilitySnapshot rows)
    hist_rows = (
        await db.scalars(
            select(VolatilitySnapshot.atm_iv)
            .where(VolatilitySnapshot.instrument_id == inst.id, VolatilitySnapshot.atm_iv.is_not(None))
            .order_by(desc(VolatilitySnapshot.snapshot_ts))
            .limit(252)
        )
    ).all()
    hist_ivs = [float(v) for v in reversed(hist_rows) if v is not None]

    atm_iv = float(primary_chain["atm_iv"]) if primary_chain.get("atm_iv") is not None else None
    ivp_dec, ivr_dec, iv_hist_status = (
        compute_iv_percentile_and_rank(atm_iv, hist_ivs)
        if atm_iv is not None
        else (None, None, "MISSING_ATM_IV")
    )
    iv_gate = evaluate_iv_regime_gate(
        is_short_vol=True,
        iv_percentile=ivp_dec,
        iv_history_status=iv_hist_status,
        require_valid_ivp_for_short_vol=False,
    )

    by_expiry: list[dict[str, Any]] = []
    primary_svi: dict[str, Any] = {}
    primary_buckets: list[dict[str, Any]] = []

    for exp_str in avail_expiries:
        exp_dt = date.fromisoformat(str(exp_str)[:10])
        ch = (
            primary_chain
            if str(primary_chain.get("expiry_date")) == exp_str
            else await analytics.get_enriched_option_chain(db, u_key, expiry_date=exp_dt, include_term_structure=False)
        )
        t_years = time_to_expiry_years(exp_dt)
        strike_iv_pairs: list[tuple[Decimal, float]] = []
        bucket_ivs: dict[str, list[float]] = {
            "DEEP_OTM_PUT": [],
            "OTM_PUT": [],
            "ATM": [],
            "OTM_CALL": [],
            "DEEP_OTM_CALL": [],
        }

        for row in ch.get("strikes") or []:
            k_dec = Decimal(str(row["strike_price"]))
            k_f = float(k_dec)
            bucket = _strike_bucket_label(k_f, spot)
            # Use OTM/ATM leg IV cleanly (PE for < spot, CE for > spot, avg for ATM)
            ivs_for_k: list[float] = []
            for leg_key in ("CE", "PE"):
                leg = row.get(leg_key)
                if not isinstance(leg, dict):
                    continue
                raw_iv = leg.get("iv") if leg.get("iv") is not None else leg.get("implied_volatility")
                if raw_iv is not None:
                    iv_num = float(raw_iv)
                    is_otm = (leg_key == "PE" and k_f <= spot) or (leg_key == "CE" and k_f >= spot)
                    if 1.0 <= iv_num <= 250.0 and is_otm:
                        ivs_for_k.append(iv_num)
            if not ivs_for_k:
                for leg_key in ("CE", "PE"):
                    leg = row.get(leg_key)
                    if not isinstance(leg, dict):
                        continue
                    raw_iv = leg.get("iv") if leg.get("iv") is not None else leg.get("implied_volatility")
                    if raw_iv is not None:
                        iv_num = float(raw_iv)
                        if 1.0 <= iv_num <= 250.0:
                            ivs_for_k.append(iv_num)
            if ivs_for_k:
                mid_iv = sum(ivs_for_k) / len(ivs_for_k)
                strike_iv_pairs.append((k_dec, mid_iv))
                bucket_ivs[bucket].append(mid_iv)

        svi_res = fit_svi_surface(
            strike_iv_pairs,
            forward_price=spot,
            t_years=t_years,
            expiry_label=exp_str,
        )
        exp_atm_iv = float(ch["atm_iv"]) if ch.get("atm_iv") is not None else None
        exp_vrp = round(exp_atm_iv - hv_val, 2) if (exp_atm_iv is not None and hv_val is not None) else None
        buckets_out = [
            {
                "bucket": b_name,
                "contracts": len(vals),
                "mean_iv_pct": round(sum(vals) / len(vals), 2) if vals else None,
                "hv_20_pct": round(hv_val, 2) if hv_val is not None else None,
                "vrp_pct": round((sum(vals) / len(vals)) - hv_val, 2)
                if (vals and hv_val is not None)
                else None,
            }
            for b_name, vals in bucket_ivs.items()
        ]
        svi_payload = {
            "expiry": exp_str,
            "fit_ok": svi_res.fit_ok,
            "params": svi_res.params,
            "rmse_iv_pct": svi_res.rmse_iv_pct,
            "skew_signal": svi_res.skew_signal,
            "wing_mispricings": svi_res.wing_mispricings,
        }
        by_expiry.append(
            {
                "expiry_date": exp_str,
                "atm_iv_pct": exp_atm_iv,
                "hv_20_pct": round(hv_val, 2) if hv_val is not None else None,
                "vrp_pct": exp_vrp,
                "iv_skew_25d": ch.get("iv_skew_25d"),
                "iv_term_spread": ch.get("iv_term_spread"),
                "svi": svi_payload,
                "strike_buckets": buckets_out,
            }
        )
        if str(exp_str) == str(primary_chain["expiry_date"]):
            primary_svi = svi_payload
            primary_buckets = buckets_out

    return {
        "underlying_name": u_key,
        "spot_price": primary_chain["spot_price"],
        "primary_expiry": primary_chain["expiry_date"],
        "atm_iv_pct": primary_chain.get("atm_iv"),
        "hv_20_pct": str(hv_20) if hv_20 is not None else None,
        "atm_vrp_pct": (
            round(atm_iv - hv_val, 2) if (atm_iv is not None and hv_val is not None) else None
        ),
        "iv_percentile": str(ivp_dec) if ivp_dec is not None else None,
        "iv_rank": str(ivr_dec) if ivr_dec is not None else None,
        "iv_history_status": iv_hist_status,
        "iv_history_samples": len(hist_ivs),
        "short_vol_gating": {
            "regime_band": iv_gate["regime_band"],
            "short_vol_allowed": bool(iv_gate["allowed"]),
            "size_multiplier": str(iv_gate["size_multiplier"]),
            "reason": iv_gate["reason"],
            "full_min_ivp": get_settings().ivp_short_vol_full_min,
            "half_min_ivp": get_settings().ivp_short_vol_half_min,
        },
        "primary_strike_buckets": primary_buckets,
        "primary_svi": primary_svi,
        "by_expiry": by_expiry,
        "provenance": primary_chain["provenance"],
    }
