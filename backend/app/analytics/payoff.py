from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

import numpy as np

from app.backtesting.charges import calculate_option_exercise_stt


@dataclass(slots=True)
class OptionLegSpec:
    option_type: str  # CE or PE
    side: str  # BUY or SELL
    strike: Decimal
    premium: Decimal
    quantity: int  # Total units (lots * lot_size)


@dataclass(slots=True)
class PayoffSummary:
    net_debit_or_credit_inr: Decimal  # +ve = debit paid, -ve = credit received
    max_profit_inr: Decimal | None  # None = theoretically unlimited
    max_loss_inr: Decimal | None  # None = theoretically unlimited (naked short!)
    is_defined_risk: bool
    breakevens: list[Decimal]
    reward_to_risk: Decimal | None


def analyze_strategy_payoff(
    legs: list[OptionLegSpec], estimated_charges_inr: Decimal = Decimal("0.00")
) -> PayoffSummary:
    """Compute exact expiry payoff vertices, max loss, max profit, and breakevens."""
    if not legs:
        raise ValueError("At least one leg is required for payoff calculation")

    net_premium_inr = Decimal("0.00")
    net_call_delta_inf = 0
    net_put_delta_zero = 0

    for leg in legs:
        qty = Decimal(leg.quantity)
        if leg.side.upper() == "BUY":
            net_premium_inr += leg.premium * qty
            if leg.option_type.upper() == "CE":
                net_call_delta_inf += leg.quantity
            else:
                net_put_delta_zero += leg.quantity
        else:
            net_premium_inr -= leg.premium * qty
            if leg.option_type.upper() == "CE":
                net_call_delta_inf -= leg.quantity
            else:
                net_put_delta_zero -= leg.quantity

    # Upside unlimited risk if net short calls; downside severe/uncapped risk if net short puts without hedge
    unlimited_upside_loss = net_call_delta_inf < 0
    uncapped_downside_short_put = net_put_delta_zero < 0
    unlimited_upside_profit = net_call_delta_inf > 0

    strikes = sorted({leg.strike for leg in legs})
    min_k = min(strikes)
    max_k = max(strikes)
    sample_points = sorted(
        {
            Decimal("0.00"),
            max(Decimal("0.00"), min_k - Decimal("1000")),
            *strikes,
            max_k + Decimal("1000"),
        }
    )

    def payoff_at(spot: Decimal) -> Decimal:
        pnl = -net_premium_inr - estimated_charges_inr
        for leg in legs:
            intrinsic = (
                max(Decimal("0"), spot - leg.strike)
                if leg.option_type.upper() == "CE"
                else max(Decimal("0"), leg.strike - spot)
            )
            qty = Decimal(leg.quantity)
            if leg.side.upper() == "BUY":
                pnl += intrinsic * qty
            else:
                pnl -= intrinsic * qty
        return pnl.quantize(Decimal("0.01"))

    pnls = [(pt, payoff_at(pt)) for pt in sample_points]

    # Exact linear interpolation for breakeven crossings between consecutive sample points
    breakevens: list[Decimal] = []
    for i in range(len(pnls) - 1):
        s1, p1 = pnls[i]
        s2, p2 = pnls[i + 1]
        if p1 == Decimal("0"):
            breakevens.append(s1.quantize(Decimal("0.01")))
        elif (p1 < 0 < p2) or (p1 > 0 > p2):
            ratio = abs(p1) / (abs(p1) + abs(p2))
            be = (s1 + (s2 - s1) * ratio).quantize(Decimal("0.01"))
            breakevens.append(be)

    # Also check upside ray beyond max_k + 1000 if unlimited profit/loss
    last_s, last_p = pnls[-1]
    if net_call_delta_inf != 0:
        slope = Decimal(net_call_delta_inf)
        if (last_p < 0 and slope > 0) or (last_p > 0 and slope < 0):
            be_ray = (last_s - last_p / slope).quantize(Decimal("0.01"))
            if be_ray > last_s:
                breakevens.append(be_ray)

    min_pnl = min(p for _, p in pnls)
    max_pnl = max(p for _, p in pnls)

    max_loss_inr = None if (unlimited_upside_loss or uncapped_downside_short_put) else max(Decimal("0.00"), -min_pnl)
    max_profit_inr = None if unlimited_upside_profit else max(Decimal("0.00"), max_pnl)
    is_defined_risk = (not unlimited_upside_loss) and (not uncapped_downside_short_put)

    rr: Decimal | None = None
    if max_loss_inr is not None and max_loss_inr > Decimal("0") and max_profit_inr is not None:
        rr = (max_profit_inr / max_loss_inr).quantize(Decimal("0.01"))

    return PayoffSummary(
        net_debit_or_credit_inr=net_premium_inr.quantize(Decimal("0.01")),
        max_profit_inr=max_profit_inr,
        max_loss_inr=max_loss_inr,
        is_defined_risk=is_defined_risk,
        breakevens=sorted(set(breakevens)),
        reward_to_risk=rr,
    )


def _expiry_pnl_at(legs: list[OptionLegSpec], spot_at_expiry: Decimal) -> Decimal:
    pnl = Decimal("0.00")
    for leg in legs:
        qty = Decimal(leg.quantity)
        if leg.option_type.upper() == "CE":
            intrinsic = max(Decimal("0"), spot_at_expiry - leg.strike)
        else:
            intrinsic = max(Decimal("0"), leg.strike - spot_at_expiry)
        if leg.side.upper() == "BUY":
            pnl += (intrinsic - leg.premium) * qty
        else:
            pnl += (leg.premium - intrinsic) * qty
    return pnl


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def compute_breakeven_pop_pct(
    *,
    legs: list[OptionLegSpec],
    spot_price: Decimal,
    vol_pct: float | None,
    t_expiry_years: float,
    rate: float = 0.068,
    estimated_charges_inr: Decimal = Decimal("0.00"),
) -> Decimal | None:
    """Breakeven-based P(profit) under a risk-neutral lognormal terminal distribution.

    Integrates the terminal density over the spot regions where expiry PnL
    (net of charges) is positive, using the exact payoff breakevens. Returns
    None when inputs needed for an honest estimate are missing (no vol, no
    spot, non-positive horizon) instead of fabricating a default.
    """
    if not legs or spot_price <= Decimal("0") or vol_pct is None or vol_pct <= 0 or t_expiry_years <= 0:
        return None
    if any(leg.option_type.upper() not in {"CE", "PE"} for leg in legs):
        return None
    summary = analyze_strategy_payoff(legs, estimated_charges_inr=estimated_charges_inr)
    charges = float(estimated_charges_inr)
    s0 = float(spot_price)
    sigma = max(0.01, min(1.50, float(vol_pct) / 100.0))
    t = max(1e-6, float(t_expiry_years))
    drift = (rate - 0.5 * sigma * sigma) * t
    vol_t = sigma * math.sqrt(t)

    def cdf_at(level: float) -> float:
        if level <= 0:
            return 0.0
        return _norm_cdf((math.log(level / s0) - drift) / vol_t)

    # Profit regions are delimited by breakevens; sample each region's sign.
    bounds = [0.0] + [float(be) for be in summary.breakevens if be > Decimal("0")]
    prob_profit = 0.0
    for idx, lo in enumerate(bounds):
        hi = bounds[idx + 1] if idx + 1 < len(bounds) else None
        if hi is not None and hi <= lo:
            continue
        probe = (lo + hi) / 2.0 if hi is not None else lo * 1.05 + 1.0
        pnl = float(_expiry_pnl_at(legs, Decimal(str(probe)))) - charges
        if pnl > 0:
            prob_profit += (cdf_at(hi) if hi is not None else 1.0) - cdf_at(lo)
    prob_profit = max(0.0, min(1.0, prob_profit))
    return Decimal(str(round(prob_profit * 100.0, 2))).quantize(Decimal("0.01"))


@dataclass(slots=True)
class SurfacePopEvResult:
    surface_pop_pct: Decimal
    managed_pop_pct: Decimal
    managed_ev_inr: Decimal
    tp_hit_prob_pct: Decimal
    sl_hit_prob_pct: Decimal
    horizon_exit_prob_pct: Decimal
    pop_method: str = "SURFACE_PAYOFF_BREAKEVEN"
    ev_method: str = "MANAGED_EXIT_DISTRIBUTION"


def _vec_bsm_price(
    spots: np.ndarray,
    strike: float,
    t_years: float,
    vol: float,
    option_type: str,
    rate: float = 0.068,
) -> np.ndarray:
    """Vectorized European BSM pricing for lattice & surface density calculations."""
    is_call = option_type.upper() in {"CE", "CALL"}
    if t_years <= 1e-6 or vol <= 1e-6:
        return np.maximum(0.0, spots - strike) if is_call else np.maximum(0.0, strike - spots)

    sqrt_t = math.sqrt(t_years)
    v_sqrt_t = vol * sqrt_t
    safe_s = np.maximum(spots, 1e-6)
    d1 = (np.log(safe_s / strike) + (rate + 0.5 * vol * vol) * t_years) / v_sqrt_t
    d2 = d1 - v_sqrt_t
    # Vectorized erf approximation via math.erf comprehension cleanly in O(N) micro-loop
    inv_rt2 = 1.0 / math.sqrt(2.0)
    nd1 = np.fromiter((0.5 * (1.0 + math.erf(float(x) * inv_rt2)) for x in d1), dtype=float, count=len(d1))
    nd2 = np.fromiter((0.5 * (1.0 + math.erf(float(x) * inv_rt2)) for x in d2), dtype=float, count=len(d2))
    disc = math.exp(-rate * t_years)
    if is_call:
        call_payoff: np.ndarray = np.maximum(0.0, spots * nd1 - strike * disc * nd2)
        return call_payoff
    put_payoff: np.ndarray = np.maximum(0.0, strike * disc * (1.0 - nd2) - spots * (1.0 - nd1))
    return put_payoff


def holding_years_act365(max_holding_minutes: int) -> float:
    """Holding horizon in ACT/365 years (single clock with expiry time).

    Market IVs are quoted on ACT/365 and ``time_to_expiry_years`` measures
    to the 15:30 IST expiry on the same basis, so the managed-exit lattice
    must advance on calendar time too — not on a 252x375 trading-minute
    basis that overstates intraday diffusion/theta by ~8x on expiry day.
    """
    return max(0, int(max_holding_minutes)) / (365.0 * 24.0 * 60.0)


def compute_surface_implied_pop_and_ev(
    *,
    legs: list[OptionLegSpec],
    spot_price: Decimal,
    t_expiry_years: float,
    surface_iv_by_strike: dict[Decimal, float] | None = None,
    fallback_iv_pct: float | None = None,
    estimated_charges_inr: Decimal = Decimal("0.00"),
    estimated_slippage_inr: Decimal = Decimal("0.00"),
    stop_loss_inr: Decimal | None = None,
    target_profit_inr: Decimal | None = None,
    max_holding_minutes: int = 180,
    rate: float = 0.068,
    num_steps: int = 20,
    physical_drift_annual: float | None = None,
    realized_vol_pct: float | None = None,
) -> SurfacePopEvResult:
    """Compute payoff-breakeven POP from implied vol surface density & EV from managed TP/SL lattice.

    Fail-closed on missing volatility (H3): with neither a usable IV surface
    nor an explicit ATM-IV fallback there is no honest EV, so raise instead
    of fabricating a 15% surface. Callers in the gating path must treat the
    raise (or pre-check the inputs) as EXPECTANCY_UNAVAILABLE.

    Managed-exit MTM is anchored to the premiums actually paid/received
    (C1): ``mtm = current model value - actual net premium paid``. Anchoring
    to the BSM model entry value instead makes EV blind to the credit/debit
    actually traded — a well-priced structure and an overpaid one would
    score identically.
    """
    s0 = max(1.0, float(spot_price))
    t_exp = max(1.0 / (365.0 * 24.0), float(t_expiry_years))
    has_surface = bool(surface_iv_by_strike)
    has_fallback = fallback_iv_pct is not None and float(fallback_iv_pct) > 0
    if not has_surface and not has_fallback:
        raise ValueError("IV_UNAVAILABLE: surface EV requires an IV surface or ATM IV")
    base_vol = (
        max(0.05, min(1.50, float(fallback_iv_pct) / 100.0))
        if fallback_iv_pct is not None and float(fallback_iv_pct) > 0
        else 0.15
    )

    # Build monotonic strike -> vol surface interpolator (linear interpolation, flat wings)
    surf_items = sorted(
        (float(k), max(0.04, min(1.50, float(v) / 100.0))) for k, v in (surface_iv_by_strike or {}).items()
    )
    surf_strikes = np.array([k for k, _ in surf_items], dtype=float) if surf_items else np.array([s0], dtype=float)
    surf_vols = np.array([v for _, v in surf_items], dtype=float) if surf_items else np.array([base_vol], dtype=float)
    if surf_items and not has_fallback:
        # No ATM fallback supplied: the flat-wing level comes from the
        # surface itself (ATM-nearest strike), never an invented constant.
        base_vol = float(surf_vols[int(np.argmin(np.abs(surf_strikes - s0)))])

    def _vol_at(k_val: float) -> float:
        return float(np.interp(k_val, surf_strikes, surf_vols))

    atm_sigma = _vol_at(s0)
    total_costs = float(estimated_charges_inr + estimated_slippage_inr)

    # 1. Surface-implied terminal spot probability density & Payoff-Breakeven POP
    grid_n = 161
    half_span = max(3.6 * atm_sigma * math.sqrt(t_exp), 0.03)
    log_s = np.linspace(math.log(s0) - half_span, math.log(s0) + half_span, grid_n)
    spot_grid = np.exp(log_s)

    # Lognormal baseline at local surface volatility + Breeden-Litzenberger skew adjustment when >= 5 strikes exist
    sig_local = np.array([_vol_at(float(k)) for k in spot_grid], dtype=float)
    drift = (rate - 0.5 * sig_local * sig_local) * t_exp
    z_grid = (log_s - math.log(s0) - drift) / (sig_local * math.sqrt(t_exp))
    lognorm_density = np.exp(-0.5 * z_grid * z_grid) / np.maximum(
        spot_grid * sig_local * math.sqrt(2.0 * math.pi * t_exp), 1e-9
    )
    ds = np.gradient(spot_grid)
    weights = np.maximum(lognorm_density * ds, 0.0)

    if len(surf_items) >= 5:
        u_grid = np.linspace(float(spot_grid[0]), float(spot_grid[-1]), grid_n)
        u_dk = float(u_grid[1] - u_grid[0])
        c_curve = np.array(
            [
                float(_vec_bsm_price(np.array([s0]), float(k_i), t_exp, _vol_at(float(k_i)), "CE", rate)[0])
                for k_i in u_grid
            ],
            dtype=float,
        )
        bl_sec = np.zeros_like(u_grid)
        bl_sec[1:-1] = np.maximum(
            0.0,
            math.exp(rate * t_exp) * (c_curve[2:] - 2.0 * c_curve[1:-1] + c_curve[:-2]) / max(u_dk * u_dk, 1e-9),
        )
        bl_interp = np.interp(spot_grid, u_grid, bl_sec)
        bl_weights = np.maximum(bl_interp * ds, 0.0)
        if np.sum(bl_weights) > 0.25:
            bl_norm = bl_weights / np.sum(bl_weights)
            ln_norm = weights / max(np.sum(weights), 1e-12)
            weights = 0.70 * bl_norm + 0.30 * ln_norm

    probs = weights / max(float(np.sum(weights)), 1e-12)

    net_entry_paid = sum(
        (float(leg.premium) * leg.quantity if leg.side.upper() == "BUY" else -float(leg.premium) * leg.quantity)
        for leg in legs
    )
    expiry_pnl = np.full(grid_n, -net_entry_paid - total_costs, dtype=float)
    for leg in legs:
        k_f = float(leg.strike)
        intr = (
            np.maximum(0.0, spot_grid - k_f)
            if leg.option_type.upper() == "CE"
            else np.maximum(0.0, k_f - spot_grid)
        )
        sign = 1.0 if leg.side.upper() == "BUY" else -1.0
        expiry_pnl += sign * intr * float(leg.quantity)

    raw_surface_pop = float(np.sum(probs[expiry_pnl > 0.0])) * 100.0
    surface_pop_pct = Decimal(str(round(min(99.5, max(0.5, raw_surface_pop)), 2))).quantize(Decimal("0.01"))

    # 2. Managed-Exit Outcome Distribution via Multi-Step Binomial MTM Barrier Lattice
    # Single ACT/365 clock (M2): holding horizon is calendar time capped at
    # expiry, with no 25%-of-expiry floor inflating theta capture.
    t_hold = min(t_exp, holding_years_act365(max_holding_minutes))
    t_hold = max(t_hold, min(t_exp, 1.0 / (365.0 * 24.0 * 60.0)))
    steps = max(8, min(24, int(num_steps)))
    dt = max(1e-6, t_hold / float(steps))
    lattice_vol = (
        max(0.04, min(1.50, float(realized_vol_pct) / 100.0)) if realized_vol_pct is not None else atm_sigma
    )
    mu_phys = float(physical_drift_annual) if physical_drift_annual is not None else rate
    u = math.exp(lattice_vol * math.sqrt(dt))
    d = 1.0 / u
    disc_step = math.exp(mu_phys * dt)
    p_up = min(0.98, max(0.02, (disc_step - d) / max(u - d, 1e-9)))
    p_dn = 1.0 - p_up

    tp_cap = float(target_profit_inr) if target_profit_inr is not None and target_profit_inr > Decimal("0") else None
    sl_cap = float(stop_loss_inr) if stop_loss_inr is not None and stop_loss_inr > Decimal("0") else None

    state_probs = np.array([1.0], dtype=float)
    tp_prob = 0.0
    sl_prob = 0.0
    horizon_ev = 0.0
    horizon_win_prob = 0.0
    horizon_total_prob = 0.0

    leg_vols = [_vol_at(float(leg.strike)) for leg in legs]
    # C1 anchor: MTM is measured against the net premium actually
    # paid/received (net_entry_paid, +ve = debit paid), so the model-vs-
    # market basis at entry (model value minus traded premiums) is carried
    # in every lattice node instead of being assumed away.
    actual_net_paid = float(net_entry_paid)

    for step_idx in range(1, steps + 1):
        # Propagate binomial probabilities to step_idx nodes
        next_probs = np.zeros(step_idx + 1, dtype=float)
        next_probs[:-1] += state_probs * p_dn
        next_probs[1:] += state_probs * p_up

        j_arr = np.arange(step_idx + 1, dtype=float)
        spots_k = s0 * (u ** j_arr) * (d ** (step_idx - j_arr))
        t_rem = max(1e-5, t_exp - step_idx * dt)

        mtm_val = np.full(step_idx + 1, -actual_net_paid, dtype=float)
        for leg, l_vol in zip(legs, leg_vols, strict=True):
            leg_px = _vec_bsm_price(spots_k, float(leg.strike), t_rem, l_vol, leg.option_type, rate)
            sign = 1.0 if leg.side.upper() == "BUY" else -1.0
            mtm_val += sign * leg_px * float(leg.quantity)

        if step_idx < steps:
            hit_tp = (mtm_val >= tp_cap) if tp_cap is not None else np.zeros(step_idx + 1, dtype=bool)
            hit_sl = (mtm_val <= -sl_cap) if sl_cap is not None else np.zeros(step_idx + 1, dtype=bool)
            # Conservative tie-break: stop loss checked if both violated
            hit_tp = hit_tp & (~hit_sl)
            if np.any(hit_tp):
                tp_prob += float(np.sum(next_probs[hit_tp]))
                next_probs[hit_tp] = 0.0
            if np.any(hit_sl):
                sl_prob += float(np.sum(next_probs[hit_sl]))
                next_probs[hit_sl] = 0.0
            state_probs = next_probs
        else:
            # Surviving horizon exits (incorporating exercise STT if settling near expiry)
            surv = next_probs
            horizon_total_prob = float(np.sum(surv))
            net_horizon = mtm_val - total_costs
            if t_rem <= 1e-4:
                for node_i in range(len(spots_k)):
                    ex_stt_tot = 0.0
                    s_node = float(spots_k[node_i])
                    for leg in legs:
                        if leg.side.upper() != "BUY":
                            continue
                        intr_n = (
                            max(0.0, s_node - float(leg.strike))
                            if leg.option_type.upper() == "CE"
                            else max(0.0, float(leg.strike) - s_node)
                        )
                        if intr_n > 0.0:
                            ex_stt_tot += float(
                                calculate_option_exercise_stt(
                                    intrinsic_value=Decimal(str(round(intr_n, 2))),
                                    quantity=leg.quantity,
                                )
                            )
                    net_horizon[node_i] -= ex_stt_tot
            if tp_cap is not None:
                net_horizon = np.minimum(net_horizon, tp_cap - total_costs)
            if sl_cap is not None:
                net_horizon = np.maximum(net_horizon, -sl_cap - total_costs)
            horizon_ev = float(np.sum(surv * net_horizon))
            horizon_win_prob = float(np.sum(surv[net_horizon > 0.0]))

    tp_net = (tp_cap - total_costs) if tp_cap is not None else 0.0
    sl_net = (-sl_cap - total_costs) if sl_cap is not None else 0.0
    managed_ev = (tp_prob * tp_net) + (sl_prob * sl_net) + horizon_ev
    managed_pop = ((tp_prob if tp_net > 0 else 0.0) + horizon_win_prob) * 100.0

    # Guard against numerical drift
    managed_pop_dec = Decimal(str(round(min(99.5, max(0.5, managed_pop)), 2))).quantize(Decimal("0.01"))
    return SurfacePopEvResult(
        surface_pop_pct=surface_pop_pct,
        managed_pop_pct=managed_pop_dec,
        managed_ev_inr=Decimal(str(round(managed_ev, 2))).quantize(Decimal("0.01")),
        tp_hit_prob_pct=Decimal(str(round(tp_prob * 100.0, 2))).quantize(Decimal("0.01")),
        sl_hit_prob_pct=Decimal(str(round(sl_prob * 100.0, 2))).quantize(Decimal("0.01")),
        horizon_exit_prob_pct=Decimal(str(round(horizon_total_prob * 100.0, 2))).quantize(Decimal("0.01")),
    )
