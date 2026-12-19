"""GEX v2: dealer gamma exposure profile, exact gamma-flip level, 0DTE wing inputs & outcome validation."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time_utils import utc_now
from app.greeks.bsm import bsm_price_and_greeks, implied_carry_yield, time_to_expiry_years
from app.models.trading import TradeJournal
from app.risk.profit_gates import group_logical_journal_trades

_GROSS_GEX_EPS_CR = 1e-6


def _leg_float(leg: dict[str, Any], key: str) -> float | None:
    raw = leg.get(key)
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _leg_usable(leg: dict[str, Any]) -> bool:
    """A leg feeds GEX only with a measured (VALID-IV) gamma.

    Legs carrying an explicit non-VALID ``iv_status`` (fallback IV,
    no two-sided quote, solver failure) are excluded; legs without the
    key (bare test/legacy payloads) are usable when a gamma is present.
    """
    status = leg.get("iv_status")
    if status is not None and str(status).upper() != "VALID":
        return False
    return _leg_float(leg, "gamma") is not None


def _swept_flip(
    legs: list[dict[str, Any]],
    *,
    spot: float,
    t_years: float,
    div_yield: float,
    strike_grid: list[float],
) -> tuple[float | None, float, list[dict[str, Any]]]:
    """Spot-swept cumulative dealer gamma G(S); flip = strict zero crossing.

    Recomputes every usable leg's gamma at hypothetical spot levels across
    the strike grid (the actual gamma-flip definition), instead of reading
    sign changes off per-strike GEX at today's spot. Returns
    (flip, gex_at_spot_cr, profile_at_strikes).
    """
    if t_years <= 0 or spot <= 0 or len(strike_grid) < 2:
        return None, 0.0, []
    diffs = [b - a for a, b in zip(strike_grid, strike_grid[1:], strict=False) if b > a]
    step = (sorted(diffs)[len(diffs) // 2] / 2.0) if diffs else spot * 0.001
    step = max(step, spot * 0.0002)
    lo, hi = strike_grid[0], strike_grid[-1]
    n_steps = int((hi - lo) / step) + 1
    if n_steps > 400:
        step = (hi - lo) / 399.0
        n_steps = 400

    def gex_at(s_level: float) -> float:
        total = 0.0
        for leg in legs:
            try:
                _p, _d, gamma, _t, _v, _r = bsm_price_and_greeks(
                    spot=s_level,
                    strike=leg["strike"],
                    t_years=t_years,
                    volatility=leg["iv"],
                    option_type=leg["option_type"],
                    dividend_yield=div_yield,
                )
            except ValueError:
                continue
            total += leg["sign"] * gamma * leg["oi"] * leg["lot"] * s_level * s_level * 0.01 / 1e7
        return total

    grid = [lo + i * step for i in range(n_steps + 1)]
    values = [gex_at(s) for s in grid]
    flip: float | None = None
    best_dist: float | None = None
    for i in range(len(grid) - 1):
        g1, g2 = values[i], values[i + 1]
        if g1 == 0.0 or g2 == 0.0 or (g1 < 0.0) == (g2 < 0.0):
            continue  # strict sign change with non-zero magnitudes only
        frac = abs(g1) / (abs(g1) + abs(g2))
        cand = grid[i] + frac * (grid[i + 1] - grid[i])
        dist = abs(cand - spot)
        if best_dist is None or dist < best_dist:
            best_dist = dist
            flip = round(cand, 2)
    profile = [{"spot": str(round(k, 2)), "gex_cr": round(gex_at(k), 4)} for k in strike_grid]
    return flip, gex_at(spot), profile


def compute_gex_v2_profile(chain: dict[str, Any]) -> dict[str, Any]:
    """Compute strike-level dealer GEX (lot-sized, crore units), gamma flip, bias, 0DTE walls.

    Honesty rules (audit H4/H2): GEX multiplies by lot size; legs without a
    VALID IV are excluded; the flip comes from a spot-swept cumulative
    gamma profile when IVs allow (``flip_method`` says which), requires a
    strict sign change, and is ``None`` when total positioning is ~zero —
    never fabricated from an empty chain.
    """
    spot = float(chain.get("spot_price") or 0.0)
    forward = _leg_float(chain, "synthetic_forward_price")
    strikes = chain.get("strikes") or []
    strike_profile: list[dict[str, Any]] = []
    total_dealer_gex = 0.0
    gross_gex = 0.0
    excluded_legs = 0
    swept_legs: list[dict[str, Any]] = []

    for row in strikes:
        try:
            k_val = float(row.get("strike_price") or 0.0)
        except (TypeError, ValueError):
            continue
        if k_val <= 0:
            continue
        entry: dict[str, Any] = {"strike_price": str(row.get("strike_price")), "strike_num": k_val}
        net_gex = 0.0
        for opt_type, sign, gex_key, oi_key in (
            ("CE", 1.0, "call_gex_cr", "ce_oi"),
            ("PE", -1.0, "put_gex_cr", "pe_oi"),
        ):
            leg = row.get(opt_type) or {}
            oi = int(leg.get("open_interest") or 0)
            lot = int(leg.get("lot_size") or 1)
            entry[oi_key] = oi
            gex = 0.0
            if leg and not _leg_usable(leg):
                excluded_legs += 1
            elif leg and spot > 0:
                gamma = _leg_float(leg, "gamma") or 0.0
                # Dealer convention: long call gamma stabilizes, short put gamma destabilizes.
                gex = sign * gamma * oi * lot * spot * spot * 0.01 / 1e7
                iv_pct = _leg_float(leg, "iv")
                if iv_pct is None:
                    iv_pct = _leg_float(leg, "implied_volatility")
                if iv_pct is not None and iv_pct > 0 and oi > 0:
                    swept_legs.append(
                        {
                            "strike": k_val,
                            "option_type": opt_type,
                            "sign": sign,
                            "oi": oi,
                            "lot": lot,
                            "iv": iv_pct / 100.0,
                        }
                    )
            entry[gex_key] = round(gex, 4)
            entry[f"{opt_type.lower()}_lot_size"] = lot
            net_gex += gex
            gross_gex += abs(gex)
        entry["net_gex_cr"] = round(net_gex, 4)
        total_dealer_gex += net_gex
        strike_profile.append(entry)

    strike_profile.sort(key=lambda x: x["strike_num"])
    strike_grid = [e["strike_num"] for e in strike_profile]
    total_net_round = round(total_dealer_gex, 2)
    has_positioning = gross_gex > _GROSS_GEX_EPS_CR and spot > 0

    gamma_flip_level: float | None = None
    flip_method = "UNAVAILABLE_NO_POSITIONING"
    gex_at_spot_cr: float | None = None
    cumulative_profile: list[dict[str, Any]] = []

    if has_positioning:
        t_years = 0.0
        exp_raw = chain.get("expiry_date")
        if exp_raw:
            try:
                from datetime import date as _date

                t_years = time_to_expiry_years(_date.fromisoformat(str(exp_raw)[:10]))
            except ValueError:
                t_years = 0.0
        div_yield = (
            implied_carry_yield(spot=spot, forward=forward, t_years=t_years)
            if forward is not None and forward > 0 and t_years > 0
            else 0.0
        )
        if swept_legs and t_years > 0:
            flip, g_at_spot, cumulative_profile = _swept_flip(
                swept_legs, spot=spot, t_years=t_years, div_yield=div_yield, strike_grid=strike_grid
            )
            gex_at_spot_cr = round(g_at_spot, 4)
            gamma_flip_level = flip
            flip_method = "SPOT_SWEPT_CUMULATIVE_GAMMA"
        else:
            # Fallback: adjacent-strike sign change of per-strike net GEX at
            # today's spot — labelled as the heuristic it is.
            flip_method = "ADJACENT_STRIKE_HEURISTIC"
            best_dist: float | None = None
            for idx in range(len(strike_profile) - 1):
                g1 = strike_profile[idx]["net_gex_cr"]
                g2 = strike_profile[idx + 1]["net_gex_cr"]
                if g1 == 0.0 or g2 == 0.0 or (g1 < 0.0) == (g2 < 0.0):
                    continue
                k1 = strike_profile[idx]["strike_num"]
                k2 = strike_profile[idx + 1]["strike_num"]
                frac = abs(g1) / (abs(g1) + abs(g2))
                cand = round(k1 + frac * (k2 - k1), 2)
                dist = abs(cand - spot)
                if best_dist is None or dist < best_dist:
                    best_dist = dist
                    gamma_flip_level = cand

    if not has_positioning:
        dealer_regime = "NO_POSITIONING"
        intraday_bias = "UNAVAILABLE"
    elif gex_at_spot_cr is not None:
        deadband = 0.02 * gross_gex
        if gex_at_spot_cr > deadband:
            dealer_regime = "POSITIVE_GAMMA_PINNING"
            intraday_bias = "MEAN_REVERSION"
        elif gex_at_spot_cr < -deadband:
            dealer_regime = "NEGATIVE_GAMMA_ACCELERATION"
            intraday_bias = "TREND_MOMENTUM"
        else:
            dealer_regime = "TRANSITION_ZONE"
            intraday_bias = "NEUTRAL"
    else:
        above_flip = (spot >= gamma_flip_level) if gamma_flip_level is not None else (total_net_round >= 0)
        if total_net_round > 0 and above_flip:
            dealer_regime = "POSITIVE_GAMMA_PINNING"
            intraday_bias = "MEAN_REVERSION"
        elif total_net_round < 0 and not above_flip:
            dealer_regime = "NEGATIVE_GAMMA_ACCELERATION"
            intraday_bias = "TREND_MOMENTUM"
        else:
            dealer_regime = "TRANSITION_ZONE"
            intraday_bias = "NEUTRAL"

    call_wall = max(
        [e for e in strike_profile if e["strike_num"] > spot], key=lambda x: x["ce_oi"], default=None
    )
    put_wall = max(
        [e for e in strike_profile if e["strike_num"] < spot], key=lambda x: x["pe_oi"], default=None
    )
    for e in strike_profile:
        e.pop("strike_num", None)

    return {
        "version": "v2",
        "total_net_gex_cr": total_net_round,
        "gross_gex_cr": round(gross_gex, 4),
        "gex_at_spot_cr": gex_at_spot_cr,
        "gamma_flip_level": str(Decimal(str(gamma_flip_level)).quantize(Decimal("0.01")))
        if gamma_flip_level is not None
        else None,
        "flip_method": flip_method,
        "dealer_regime": dealer_regime,
        "intraday_bias_signal": intraday_bias,
        "excluded_legs": excluded_legs,
        "cumulative_gamma_profile": cumulative_profile,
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
