"""Fine-grid POP/EV engine for the POP Strategy Generator (Track A).

Expiry POP/EV are integrated over the generator's own fine density grid
(>=1201 log-spaced points) with the exact payoff breakevens (and strike
kinks) snapped into the integration mesh, so charge-induced breakeven
shifts of a few points move POP correctly at 1-day horizons — the existing
161-point surface grid cannot resolve those. The risk-neutral density is
Breeden-Litzenberger from the SVI call curve when the SVI fit is accepted,
else BL from market IVs, else a smile-vol lognormal, else an ATM lognormal.
A physical (realized-vol, regime-drift) density provides the conservative
rank POP = min(RN, physical). Managed-exit EV/POP reuse
``compute_surface_implied_pop_and_ev``. All maths is deterministic; the
Monte-Carlo cross-check samples the density grid with a fixed seed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

import numpy as np
from scipy.special import ndtr

from app.analytics.payoff import (
    OptionLegSpec,
    analyze_strategy_payoff,
    compute_surface_implied_pop_and_ev,
)
from app.core.time_utils import IST, to_ist
from app.generator.structures import ChainView
from app.volatility.svi import evaluate_raw_svi_total_variance

_GRID_POINTS = 1601
_DEFAULT_RATE = 0.068
_MC_DIVERGENCE_PP = 1.5


@dataclass(slots=True)
class DensityGrid:
    spots: np.ndarray
    probs: np.ndarray  # probability masses per grid point, sum ~= 1
    method: str  # BL_SVI | BL_MARKET | LOGNORMAL_SMILE | LOGNORMAL_ATM | PHYSICAL_LOGNORMAL
    cdf: np.ndarray | None = None
    dens_per_pt: np.ndarray | None = None


@dataclass(slots=True)
class PopResult:
    pop_rn_pct: Decimal
    pop_physical_pct: Decimal | None
    pop_rank_pct: Decimal
    density_method: str
    physical_method: str | None
    mc_pop_pct: Decimal
    mc_paths: int
    mc_agreement_pp: Decimal
    pop_iv_plus2_pct: Decimal
    pop_iv_minus2_pct: Decimal
    pop_spot_up_half_pct: Decimal
    pop_spot_down_half_pct: Decimal
    stability_pp: Decimal  # max |dPOP| for +-0.5% spot
    expiry_ev_inr: Decimal
    managed_ev_inr: Decimal
    managed_pop_pct: Decimal
    tp_hit_pct: Decimal
    sl_hit_pct: Decimal
    warnings: list[str]
    horizon_used: str = "AUTO"
    holding_minutes_used: int = 240


def resolve_holding_minutes(
    horizon: str,
    *,
    expiry_date: date,
    as_of_utc: datetime,
    strategy_default_minutes: int = 240,
) -> tuple[str, int]:
    """Resolve effective holding horizon (mode, ACT/365 minutes) matching expiry DTE.

    - INTRADAY: min(strategy_default_minutes, remaining mins to 15:30 IST on snapshot day), floor 15m.
    - TO_EXPIRY: minutes from snapshot time to expiry_date 15:30 IST, floor 15m.
    - AUTO: INTRADAY on 0-DTE, TO_EXPIRY on multi-day expiries.
    """
    as_of_ist = to_ist(as_of_utc)
    mode_u = (horizon or "AUTO").strip().upper()
    if mode_u not in {"AUTO", "INTRADAY", "TO_EXPIRY"}:
        mode_u = "AUTO"
    effective_mode = ("INTRADAY" if expiry_date <= as_of_ist.date() else "TO_EXPIRY") if mode_u == "AUTO" else mode_u
    if effective_mode == "INTRADAY":
        eod_ist = datetime.combine(as_of_ist.date(), time(15, 30), tzinfo=IST)
        remaining = int((eod_ist - as_of_ist).total_seconds() // 60)
        cap = max(15, int(strategy_default_minutes or 240))
        mins = max(15, min(cap, remaining)) if remaining > 0 else cap
        return "INTRADAY", mins
    exp_ist = datetime.combine(expiry_date, time(15, 30), tzinfo=IST)
    exp_mins = int((exp_ist - as_of_ist).total_seconds() // 60)
    return "TO_EXPIRY", max(15, exp_mins)


def _pct(value: float) -> Decimal:
    return Decimal(str(round(max(0.0, min(100.0, value)), 2))).quantize(Decimal("0.01"))


def _inr(value: float) -> Decimal:
    return Decimal(str(round(value, 2))).quantize(Decimal("0.01"))


def _market_iv_map(view: ChainView) -> dict[Decimal, float]:
    """OTM-side market IV per strike (analyzer convention), from legs."""
    fwd = float(view.forward if view.forward is not None else view.spot)
    out: dict[Decimal, float] = {}
    for strike in view.strikes:
        order = ("PE", "CE") if float(strike) < fwd else ("CE", "PE")
        for opt_type in order:
            leg = view.legs.get((strike, opt_type))
            if leg is not None and leg.iv_pct is not None:
                out[strike] = float(leg.iv_pct)
                break
    return out


def _interp_vol_fn(iv_map: dict[Decimal, float], vol_shift_pts: float):
    items = sorted((float(k), float(v)) for k, v in iv_map.items())
    ks = np.array([k for k, _ in items], dtype=float)
    vs = np.array([v for _, v in items], dtype=float)

    def vol_at(k_val: np.ndarray) -> np.ndarray:
        return np.asarray(np.clip((np.interp(k_val, ks, vs) + vol_shift_pts) / 100.0, 0.01, 2.5), dtype=float)

    return vol_at


def _svi_vol_fn(view: ChainView, vol_shift_pts: float):
    svi = view.svi
    assert svi is not None  # guarded by caller
    params = svi.params
    fwd = max(1.0, float(svi.forward_price))
    t_fit = max(1e-6, float(svi.t_years))

    def vol_at(k_val: np.ndarray) -> np.ndarray:
        k_log = np.log(np.maximum(k_val, 1e-6) / fwd)
        w = np.asarray(
            evaluate_raw_svi_total_variance(
                k_log,
                a=float(params["a"]),
                b=float(params["b"]),
                rho=float(params["rho"]),
                m=float(params["m"]),
                sigma=float(params["sigma"]),
            ),
            dtype=float,
        )
        vol = np.sqrt(np.maximum(w, 1e-10) / t_fit) + vol_shift_pts / 100.0
        return np.asarray(np.clip(vol, 0.01, 2.5), dtype=float)

    return vol_at


def _atm_vol(view: ChainView, vol_shift_pts: float = 0.0) -> float | None:
    spot_f = float(view.spot)
    if view.surface_iv_by_strike:
        vol = float(_interp_vol_fn(view.surface_iv_by_strike, vol_shift_pts)(np.array([spot_f]))[0])
        return vol
    if view.atm_iv_pct is not None:
        return max(0.01, (float(view.atm_iv_pct) + vol_shift_pts) / 100.0)
    return None


def _bsm_call_vec(spot: float, strikes: np.ndarray, t_years: float, vols: np.ndarray, rate: float) -> np.ndarray:
    sqrt_t = math.sqrt(max(t_years, 1e-10))
    v_sqrt_t = np.maximum(vols * sqrt_t, 1e-10)
    d1 = (np.log(max(spot, 1e-6) / np.maximum(strikes, 1e-6)) + (rate + 0.5 * vols * vols) * t_years) / v_sqrt_t
    d2 = d1 - v_sqrt_t
    disc = math.exp(-rate * t_years)
    return np.asarray(np.maximum(0.0, spot * ndtr(d1) - strikes * disc * ndtr(d2)), dtype=float)


def _finalize_density(spots: np.ndarray, probs: np.ndarray, method: str) -> DensityGrid:
    total = float(np.sum(probs))
    norm_probs = np.asarray(probs / max(total, 1e-12), dtype=float)
    cdf = np.asarray(np.cumsum(norm_probs), dtype=float)
    cdf = cdf / max(float(cdf[-1]), 1e-12)
    ds = np.gradient(spots)
    dens_per_pt = np.asarray(norm_probs / np.maximum(ds, 1e-12), dtype=float)
    return DensityGrid(spots=spots, probs=norm_probs, method=method, cdf=cdf, dens_per_pt=dens_per_pt)


def _bl_density(
    *,
    spot: float,
    spots: np.ndarray,
    t_years: float,
    rate: float,
    vol_at,
    method: str,
) -> DensityGrid | None:
    """Breeden-Litzenberger density from a BSM call curve; None when insane."""
    n = len(spots)
    k_grid = np.linspace(float(spots[0]), float(spots[-1]), n)
    dk = float(k_grid[1] - k_grid[0])
    if dk <= 0:
        return None
    vols = vol_at(k_grid)
    calls = _bsm_call_vec(spot, k_grid, t_years, vols, rate)
    dens = np.zeros(n, dtype=float)
    dens[1:-1] = math.exp(rate * t_years) * (calls[2:] - 2.0 * calls[1:-1] + calls[:-2]) / (dk * dk)
    dens[0] = dens[1]
    dens[-1] = dens[-2]
    if not np.all(np.isfinite(dens)):
        return None
    neg_mass = float(-np.sum(np.minimum(dens, 0.0)) * dk)
    dens = np.maximum(dens, 0.0)
    mass = float(np.sum(dens) * dk)
    if not (0.5 <= mass <= 1.5) or neg_mass > 0.05:
        return None
    dens_on_grid = np.interp(spots, k_grid, dens)
    ds = np.gradient(spots)
    probs = np.maximum(dens_on_grid * ds, 0.0)
    total = float(np.sum(probs))
    if total <= 0:
        return None
    return _finalize_density(spots, probs, method)


def _lognormal_density(
    *,
    spot: float,
    spots: np.ndarray,
    t_years: float,
    drift_annual: float,
    vol_at,
    method: str,
) -> DensityGrid:
    vols = vol_at(spots)
    mean_log = math.log(spot) + (drift_annual - 0.5 * vols * vols) * t_years
    sd_log = np.maximum(vols * math.sqrt(max(t_years, 1e-10)), 1e-10)
    z = (np.log(spots) - mean_log) / sd_log
    dens = np.exp(-0.5 * z * z) / np.maximum(spots * sd_log * math.sqrt(2.0 * math.pi), 1e-12)
    ds = np.gradient(spots)
    probs = np.maximum(dens * ds, 0.0)
    return _finalize_density(spots, probs, method)


def _grid_spots(spot: float, atm_vol: float, t_years: float) -> np.ndarray:
    span = max(5.0 * atm_vol * math.sqrt(max(t_years, 1e-10)), 0.04)
    return np.exp(np.linspace(math.log(spot) - span, math.log(spot) + span, _GRID_POINTS))


def build_density(
    view: ChainView,
    *,
    t_years: float,
    rate: float = _DEFAULT_RATE,
    vol_shift_pts: float = 0.0,
    spot_mult: float = 1.0,
) -> DensityGrid:
    """Risk-neutral terminal density for the view (cached on the view).

    BL from the SVI call curve when the SVI fit is accepted and >=5 surface
    strikes exist and the BL mass is sane; else BL from market IVs; else a
    smile-vol lognormal; else an ATM lognormal. ``vol_shift_pts`` /
    ``spot_mult`` build the sensitivity densities (same vols by strike).
    """
    cache_key = ("RN", round(float(t_years), 8), float(rate), float(vol_shift_pts), float(spot_mult))
    cached: DensityGrid | None = view.density_cache.get(cache_key)
    if cached is not None:
        return cached
    if vol_shift_pts == 0.0 and spot_mult == 1.0 and view.density is not None:
        return view.density

    atm_vol = _atm_vol(view, vol_shift_pts)
    if atm_vol is None:
        raise ValueError("IV_UNAVAILABLE: density requires an IV surface or ATM IV")
    spot = float(view.spot) * spot_mult
    t_eff = max(1e-6, float(t_years))
    spots = _grid_spots(spot, atm_vol, t_eff)

    density: DensityGrid | None = None
    if view.svi is not None and view.svi.fit_ok and len(view.surface_iv_by_strike) >= 5:
        density = _bl_density(
            spot=spot, spots=spots, t_years=t_eff, rate=rate, vol_at=_svi_vol_fn(view, vol_shift_pts), method="BL_SVI"
        )
    if density is None:
        market_map = _market_iv_map(view)
        if len(market_map) >= 5:
            density = _bl_density(
                spot=spot,
                spots=spots,
                t_years=t_eff,
                rate=rate,
                vol_at=_interp_vol_fn(market_map, vol_shift_pts),
                method="BL_MARKET",
            )
    if density is None:
        if len(view.surface_iv_by_strike) >= 2:
            density = _lognormal_density(
                spot=spot,
                spots=spots,
                t_years=t_eff,
                drift_annual=rate,
                vol_at=_interp_vol_fn(view.surface_iv_by_strike, vol_shift_pts),
                method="LOGNORMAL_SMILE",
            )
        else:
            density = _lognormal_density(
                spot=spot,
                spots=spots,
                t_years=t_eff,
                drift_annual=rate,
                vol_at=lambda _k: np.full_like(np.asarray(_k, dtype=float), atm_vol),
                method="LOGNORMAL_ATM",
            )

    view.density_cache[cache_key] = density
    if vol_shift_pts == 0.0 and spot_mult == 1.0:
        view.density = density
    return density


def _regime_terms(regime_probs: dict[str, float] | None) -> tuple[float, float, float]:
    """(p_up, p_down, p_high_vol) parsed tolerantly from regime-lab probs."""
    if not regime_probs:
        return 0.0, 0.0, 0.0
    probs: dict[str, Any] = dict(regime_probs)
    nested = probs.get("probabilities")
    if isinstance(nested, dict):
        probs = {**probs, **nested}
    p_up = p_down = p_hv = 0.0
    for key, raw in probs.items():
        try:
            value = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        k = str(key).upper()
        if "HIGH_VOL" in k or k in {"P_HV", "HV"}:
            p_hv = max(p_hv, value)
        elif "BULL" in k or k in {"P_UP", "UP", "TREND_UP"}:
            p_up = max(p_up, value)
        elif "BEAR" in k or k in {"P_DOWN", "DOWN", "TREND_DOWN"}:
            p_down = max(p_down, value)
    clamp = lambda v: max(0.0, min(1.0, v))  # noqa: E731
    return clamp(p_up), clamp(p_down), clamp(p_hv)


def build_physical_density(
    view: ChainView,
    *,
    t_years: float,
    realized_vol_pct: float | None,
    regime_probs: dict[str, float] | None,
) -> DensityGrid | None:
    """Physical lognormal density: HV20 vol blended toward IV by P(high vol).

    sigma_phys = sigma_rv*(1-p_hv) + sigma_iv*p_hv. Regime drift over the
    horizon is (p_up - p_down) * 0.5 * sigma_phys * sqrt(T) in log terms
    (drift_annual = (p_up - p_down) * 0.5 * sigma_phys / sqrt(T), capped by
    construction at +-0.5 sigma/sqrt(T)). No regime evidence -> drift 0.
    Returns None when realized vol is unavailable.
    """
    if realized_vol_pct is None or float(realized_vol_pct) <= 0:
        return None
    cache_key = (
        "PHYS",
        round(float(t_years), 8),
        round(float(realized_vol_pct), 4),
        tuple(sorted((str(k), float(v)) for k, v in (regime_probs or {}).items() if isinstance(v, (int, float)))),
    )
    cached_phys: DensityGrid | None = view.density_cache.get(cache_key)
    if cached_phys is not None:
        return cached_phys

    t_eff = max(1e-6, float(t_years))
    sigma_rv = float(realized_vol_pct) / 100.0
    sigma_iv = _atm_vol(view) or sigma_rv
    p_up, p_down, p_hv = _regime_terms(regime_probs)
    sigma_phys = max(0.01, min(2.0, sigma_rv * (1.0 - p_hv) + sigma_iv * p_hv))
    drift_annual = (p_up - p_down) * 0.5 * sigma_phys / math.sqrt(t_eff)
    spot = float(view.spot)
    spots = _grid_spots(spot, sigma_phys, t_eff)
    density = _lognormal_density(
        spot=spot,
        spots=spots,
        t_years=t_eff,
        drift_annual=drift_annual,
        vol_at=lambda _k: np.full_like(np.asarray(_k, dtype=float), sigma_phys),
        method="PHYSICAL_LOGNORMAL",
    )
    view.density_cache[cache_key] = density
    return density


def _payoff_vec(legs: list[OptionLegSpec], spots: np.ndarray, total_costs: float) -> np.ndarray:
    net_paid = sum(
        float(leg.premium) * leg.quantity if leg.side.upper() == "BUY" else -float(leg.premium) * leg.quantity
        for leg in legs
    )
    pnl = np.full(len(spots), -net_paid - total_costs, dtype=float)
    for leg in legs:
        k_f = float(leg.strike)
        intrinsic = np.maximum(0.0, spots - k_f) if leg.option_type.upper() == "CE" else np.maximum(0.0, k_f - spots)
        sign = 1.0 if leg.side.upper() == "BUY" else -1.0
        pnl += sign * intrinsic * float(leg.quantity)
    return pnl


def integrate_pop_ev(
    density: DensityGrid,
    legs: list[OptionLegSpec],
    *,
    total_costs_inr: float,
    breakevens: list[float],
) -> tuple[float, float]:
    """Exact-region expiry (POP %, EV INR) over a density grid.

    Breakevens and strike kinks are snapped into the integration mesh, so
    each segment has constant payoff sign and linear payoff; POP is the
    density mass of profit segments and EV the trapezoid of payoff x
    density. Shared by ``evaluate_pop_ev`` and the adjustment-plan scan.
    """
    spots = density.spots
    if density.dens_per_pt is not None:
        dens = density.dens_per_pt
    else:
        ds = np.gradient(spots)
        dens = density.probs / np.maximum(ds, 1e-12)
    lo, hi = float(spots[0]), float(spots[-1])
    snap = [b for b in breakevens if lo < b < hi] + [float(leg.strike) for leg in legs if lo < float(leg.strike) < hi]
    if snap:
        aug = np.unique(np.concatenate([spots, np.array(snap, dtype=float)]))
        dens_aug = np.interp(aug, spots, dens)
    else:
        aug = spots
        dens_aug = dens
    payoff_aug = _payoff_vec(legs, aug, total_costs_inr)
    widths = np.diff(aug)
    seg_mass = 0.5 * (dens_aug[1:] + dens_aug[:-1]) * widths
    total_mass = float(np.sum(seg_mass))
    if total_mass <= 0:
        return 0.0, 0.0
    mids = 0.5 * (aug[1:] + aug[:-1])
    payoff_mid = _payoff_vec(legs, mids, total_costs_inr)
    pop = float(np.sum(seg_mass[payoff_mid > 0.0])) / total_mass * 100.0
    seg_ev = 0.5 * (payoff_aug[1:] * dens_aug[1:] + payoff_aug[:-1] * dens_aug[:-1]) * widths
    ev = float(np.sum(seg_ev)) / total_mass
    return pop, ev


def evaluate_pop_ev(
    *,
    legs: list[OptionLegSpec],
    view: ChainView,
    charges_inr: Decimal,
    slippage_inr: Decimal,
    t_expiry_years: float,
    tp_cap_inr: Decimal | None,
    sl_cap_inr: Decimal | None,
    max_holding_minutes: int,
    realized_vol_pct: float | None,
    regime_probs: dict[str, float] | None,
    mc_paths: int = 20000,
    mc_seed: int = 20261222,
    horizon_used: str = "AUTO",
) -> PopResult:
    """Full POP/EV evaluation: RN + physical POP, MC check, sensitivities, managed EV.

    pop_rank = min(pop_rn, pop_physical) when a physical density exists,
    else pop_rn; an MC divergence > 1.5pp adds a POP_MC_DIVERGENCE warning
    and caps pop_rank at the MC estimate. Managed EV/POP come from
    ``compute_surface_implied_pop_and_ev`` (fail-closed ValueError
    propagates). The managed lattice runs on risk-neutral drift, matching
    the live gating convention (H4); realized vol feeds its diffusion.
    """
    if not legs:
        raise ValueError("POP evaluation requires at least one leg")
    if t_expiry_years <= 0:
        raise ValueError("POP evaluation requires a positive time to expiry")
    total_costs_dec = charges_inr + slippage_inr
    total_costs = float(total_costs_dec)
    summary = analyze_strategy_payoff(legs, estimated_charges_inr=total_costs_dec)
    breakevens = [float(b) for b in summary.breakevens]

    density = build_density(view, t_years=t_expiry_years)
    pop_rn, expiry_ev = integrate_pop_ev(density, legs, total_costs_inr=total_costs, breakevens=breakevens)

    physical = build_physical_density(
        view, t_years=t_expiry_years, realized_vol_pct=realized_vol_pct, regime_probs=regime_probs
    )
    pop_physical: float | None = None
    if physical is not None:
        pop_physical, _ = integrate_pop_ev(physical, legs, total_costs_inr=total_costs, breakevens=breakevens)
    pop_rank = min(pop_rn, pop_physical) if pop_physical is not None else pop_rn

    warnings: list[str] = []
    if physical is None:
        warnings.append("PHYSICAL_POP_UNAVAILABLE")

    # Seeded MC cross-check sampling the density grid (precomputed inverse CDF).
    paths = max(100, int(mc_paths))
    rng = np.random.default_rng(int(mc_seed))
    if density.cdf is not None:
        cdf = density.cdf
    else:
        cdf = np.cumsum(density.probs)
        cdf = cdf / max(float(cdf[-1]), 1e-12)
    samples = np.interp(rng.random(paths), cdf, density.spots)
    mc_pop = float(np.mean(_payoff_vec(legs, samples, total_costs) > 0.0)) * 100.0
    mc_agreement = abs(mc_pop - pop_rn)
    if mc_agreement > _MC_DIVERGENCE_PP:
        warnings.append("POP_MC_DIVERGENCE")
        pop_rank = min(pop_rank, mc_pop)

    # Sensitivities: vols +-2pts (rebuilt density), spot +-0.5% (re-centred).
    pop_iv_plus, _ = integrate_pop_ev(
        build_density(view, t_years=t_expiry_years, vol_shift_pts=2.0),
        legs,
        total_costs_inr=total_costs,
        breakevens=breakevens,
    )
    pop_iv_minus, _ = integrate_pop_ev(
        build_density(view, t_years=t_expiry_years, vol_shift_pts=-2.0),
        legs,
        total_costs_inr=total_costs,
        breakevens=breakevens,
    )
    pop_spot_up, _ = integrate_pop_ev(
        build_density(view, t_years=t_expiry_years, spot_mult=1.005),
        legs,
        total_costs_inr=total_costs,
        breakevens=breakevens,
    )
    pop_spot_down, _ = integrate_pop_ev(
        build_density(view, t_years=t_expiry_years, spot_mult=0.995),
        legs,
        total_costs_inr=total_costs,
        breakevens=breakevens,
    )
    stability = max(abs(pop_spot_up - pop_rn), abs(pop_spot_down - pop_rn))

    managed = compute_surface_implied_pop_and_ev(
        legs=legs,
        spot_price=view.spot,
        t_expiry_years=t_expiry_years,
        surface_iv_by_strike=view.surface_iv_by_strike or None,
        fallback_iv_pct=float(view.atm_iv_pct) if view.atm_iv_pct is not None else None,
        estimated_charges_inr=charges_inr,
        estimated_slippage_inr=slippage_inr,
        stop_loss_inr=sl_cap_inr,
        target_profit_inr=tp_cap_inr,
        max_holding_minutes=max_holding_minutes,
        realized_vol_pct=realized_vol_pct,
    )

    return PopResult(
        pop_rn_pct=_pct(pop_rn),
        pop_physical_pct=_pct(pop_physical) if pop_physical is not None else None,
        pop_rank_pct=_pct(pop_rank),
        density_method=density.method,
        physical_method=physical.method if physical is not None else None,
        mc_pop_pct=_pct(mc_pop),
        mc_paths=paths,
        mc_agreement_pp=Decimal(str(round(mc_agreement, 2))).quantize(Decimal("0.01")),
        pop_iv_plus2_pct=_pct(pop_iv_plus),
        pop_iv_minus2_pct=_pct(pop_iv_minus),
        pop_spot_up_half_pct=_pct(pop_spot_up),
        pop_spot_down_half_pct=_pct(pop_spot_down),
        stability_pp=Decimal(str(round(stability, 2))).quantize(Decimal("0.01")),
        expiry_ev_inr=_inr(expiry_ev),
        managed_ev_inr=managed.managed_ev_inr,
        managed_pop_pct=managed.managed_pop_pct,
        tp_hit_pct=managed.tp_hit_prob_pct,
        sl_hit_pct=managed.sl_hit_prob_pct,
        warnings=warnings,
        horizon_used=horizon_used,
        holding_minutes_used=int(max_holding_minutes),
    )
