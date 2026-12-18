"""GEX v2: dealer gamma exposure profile, exact gamma-flip level, 0DTE wing inputs & outcome validation."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time_utils import utc_now
from app.models.trading import TradeJournal
from app.risk.profit_gates import group_logical_journal_trades


def compute_gex_v2_profile(chain: dict[str, Any]) -> dict[str, Any]:
    """Compute strike-level dealer GEX, interpolated gamma-flip, bias, and 0DTE strike-selection walls."""
    spot = float(chain.get("synthetic_forward_price") or chain.get("spot_price") or 0.0)
    strikes = chain.get("strikes") or []
    strike_profile: list[dict[str, Any]] = []
    pos_walls: list[dict[str, Any]] = []
    neg_pockets: list[dict[str, Any]] = []
    total_dealer_gex = 0.0

    for row in strikes:
        try:
            k_val = float(row.get("strike_price") or 0.0)
        except (TypeError, ValueError):
            continue
        ce = row.get("CE") or {}
        pe = row.get("PE") or {}
        ce_gamma = float(ce.get("gamma") or 0.0)
        pe_gamma = float(pe.get("gamma") or 0.0)
        ce_oi = int(ce.get("open_interest") or 0)
        pe_oi = int(pe.get("open_interest") or 0)

        # Dealer convention: long call OI (call gamma > 0 stabilizes spot) vs short put OI (put gamma destabilizes)
        call_gex = (ce_gamma * ce_oi * (spot * spot) * 0.01) / 1e7 if spot > 0 else 0.0
        put_gex = -(pe_gamma * pe_oi * (spot * spot) * 0.01) / 1e7 if spot > 0 else 0.0
        net_gex = round(call_gex + put_gex, 4)
        total_dealer_gex += net_gex
        entry = {
            "strike_price": str(row.get("strike_price")),
            "strike_num": k_val,
            "call_gex_cr": round(call_gex, 4),
            "put_gex_cr": round(put_gex, 4),
            "net_gex_cr": net_gex,
            "ce_oi": ce_oi,
            "pe_oi": pe_oi,
        }
        strike_profile.append(entry)
        if net_gex > 0 and k_val > spot:
            pos_walls.append(entry)
        if net_gex < 0 and k_val < spot:
            neg_pockets.append(entry)

    strike_profile.sort(key=lambda x: x["strike_num"])
    gamma_flip_level: float | None = None
    best_dist: float | None = None
    for idx in range(len(strike_profile) - 1):
        k1 = strike_profile[idx]["strike_num"]
        g1 = strike_profile[idx]["net_gex_cr"]
        k2 = strike_profile[idx + 1]["strike_num"]
        g2 = strike_profile[idx + 1]["net_gex_cr"]
        if (g1 <= 0.0 <= g2) or (g1 >= 0.0 >= g2):
            denom = abs(g2 - g1)
            frac = abs(0.0 - g1) / denom if denom > 1e-9 else 0.5
            flip_k = round(k1 + frac * (k2 - k1), 2)
            dist = abs(flip_k - spot)
            if best_dist is None or dist < best_dist:
                best_dist = dist
                gamma_flip_level = flip_k

    total_net_round = round(total_dealer_gex, 2)
    above_flip = (spot >= gamma_flip_level) if (gamma_flip_level is not None and spot > 0) else (total_net_round >= 0)
    if total_net_round > 0 and above_flip:
        dealer_regime = "POSITIVE_GAMMA_PINNING"
        intraday_bias = "MEAN_REVERSION"
    elif total_net_round < 0 and not above_flip:
        dealer_regime = "NEGATIVE_GAMMA_ACCELERATION"
        intraday_bias = "TREND_MOMENTUM"
    else:
        dealer_regime = "TRANSITION_ZONE"
        intraday_bias = "NEUTRAL"

    call_wall = (
        max([e for e in strike_profile if e["strike_num"] > spot], key=lambda x: x["ce_oi"], default=None)
    )
    put_wall = (
        max([e for e in strike_profile if e["strike_num"] < spot], key=lambda x: x["pe_oi"], default=None)
    )
    for e in strike_profile:
        e.pop("strike_num", None)

    return {
        "version": "v2",
        "total_net_gex_cr": total_net_round,
        "gamma_flip_level": str(Decimal(str(gamma_flip_level)).quantize(Decimal("0.01")))
        if gamma_flip_level is not None
        else chain.get("gamma_flip_strike"),
        "dealer_regime": dealer_regime,
        "intraday_bias_signal": intraday_bias,
        "zero_dte_strike_inputs": {
            "iron_fly_center_strike": chain.get("max_pain_strike") or chain.get("atm_strike"),
            "recommended_short_call_strike": call_wall["strike_price"] if call_wall else None,
            "recommended_short_put_strike": put_wall["strike_price"] if put_wall else None,
        },
        "strike_profile": strike_profile,
        "may_gate_trades": False,  # Always telemetry-only until DB outcome validation proves positive edge
        "validation_status": "PENDING_RECORDED_OUTCOME_VALIDATION",
    }


async def evaluate_gex_v2_outcome_validation(
    db: AsyncSession,
    *,
    underlying_name: str | None = None,
    min_samples: int = 20,
    lookback_days: int = 120,
) -> dict[str, Any]:
    """Check whether GEX v2 signals have positive validated expectancy in recorded TradeJournal outcomes."""
    since = utc_now() - timedelta(days=max(7, lookback_days))
    stmt = (
        select(TradeJournal)
        .where(
            TradeJournal.outcome_status.in_(["WIN", "LOSS", "BREAKEVEN"]),
            TradeJournal.exit_ts >= since,
        )
        .order_by(desc(TradeJournal.exit_ts))
        .limit(400)
    )
    if underlying_name:
        stmt = stmt.where(TradeJournal.underlying_name == underlying_name.strip().upper())
    rows = list((await db.scalars(stmt)).all())
    logical = group_logical_journal_trades(rows)

    gex_aligned: list[float] = []
    other: list[float] = []
    for tr in logical:
        head = tr["legs"][0]
        snap = dict(head.decision_snapshot or {})
        gex_reg = str(snap.get("gex_dealer_regime") or snap.get("gex_regime") or "").upper()
        if not gex_reg:
            continue
        is_aligned = bool(snap.get("gex_aligned", True))
        if is_aligned:
            gex_aligned.append(float(tr["net_pnl_inr"]))
        else:
            other.append(float(tr["net_pnl_inr"]))

    samples = len(gex_aligned)
    aligned_exp = round(sum(gex_aligned) / samples, 2) if samples > 0 else 0.0
    aligned_wr = round((sum(1 for x in gex_aligned if x > 0) / samples) * 100.0, 2) if samples > 0 else 0.0
    kill_triggered = samples >= min_samples and aligned_exp <= 0.0
    validated = (not kill_triggered) and samples >= min_samples and aligned_exp > 0.0 and aligned_wr >= 50.0
    if not get_settings().gex_v2_enforce_validation_gate:
        may_gate = True
    else:
        may_gate = validated

    return {
        "feature": "GEX_V2",
        "profit_term": "EDGE",
        "validated_samples": samples,
        "required_samples": min_samples,
        "aligned_expectancy_inr": aligned_exp,
        "aligned_win_rate_pct": aligned_wr,
        "other_samples": len(other),
        "validated": validated,
        "may_gate_trades": may_gate,
        "kill_criterion": f"Post-validation GEX-aligned net expectancy <= 0 over >={min_samples} recorded outcomes",
        "kill_triggered": kill_triggered,
        "status": "KILLED" if kill_triggered else ("ACTIVE_GATING" if validated else "SHADOW_TELEMETRY_ONLY"),
    }
