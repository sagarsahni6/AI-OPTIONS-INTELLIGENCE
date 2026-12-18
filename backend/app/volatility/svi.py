"""Stochastic Volatility Inspired (SVI) surface fitting & wing mispricing signals."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import numpy as np
from scipy.optimize import least_squares

from app.core.config import get_settings


@dataclass(slots=True)
class SVIFitResult:
    expiry: str
    forward_price: float
    t_years: float
    params: dict[str, float]  # a, b, rho, m, sigma
    rmse_iv_pct: float
    surface_iv_by_strike: dict[Decimal, float]
    wing_mispricings: list[dict[str, Any]]
    skew_signal: str
    fit_ok: bool


def evaluate_raw_svi_total_variance(
    k: float | np.ndarray,
    *,
    a: float,
    b: float,
    rho: float,
    m: float,
    sigma: float,
) -> float | np.ndarray:
    """Gatheral raw SVI: w(k) = a + b * (rho * (k - m) + sqrt((k - m)^2 + sigma^2))."""
    diff = k - m
    return a + b * (rho * diff + np.sqrt(diff * diff + sigma * sigma))


def fit_svi_surface(
    strike_iv_pairs: list[tuple[Decimal, float]],
    *,
    forward_price: float,
    t_years: float,
    expiry_label: str = "",
    mispricing_threshold_pts: float | None = None,
) -> SVIFitResult:
    """Fit bounded Gatheral SVI to observed market IVs across log-moneyness k = ln(K/F)."""
    thresh = float(
        mispricing_threshold_pts
        if mispricing_threshold_pts is not None
        else get_settings().svi_wing_mispricing_threshold_pts
    )
    fwd = max(1.0, float(forward_price))
    t_eff = max(1.0 / 365.0, float(t_years))

    valid_pts = [(k_dec, float(iv)) for k_dec, iv in strike_iv_pairs if float(k_dec) > 0 and 1.0 <= float(iv) <= 250.0]
    if len(valid_pts) < 4:
        fallback_map = {k: round(iv, 4) for k, iv in valid_pts}
        return SVIFitResult(
            expiry=expiry_label,
            forward_price=round(fwd, 2),
            t_years=round(t_eff, 6),
            params={"a": 0.0, "b": 0.0, "rho": 0.0, "m": 0.0, "sigma": 0.1},
            rmse_iv_pct=0.0,
            surface_iv_by_strike=fallback_map,
            wing_mispricings=[],
            skew_signal="INSUFFICIENT_STRIKES",
            fit_ok=False,
        )

    valid_pts.sort(key=lambda item: float(item[0]))
    strikes_f = np.array([float(k) for k, _ in valid_pts], dtype=float)
    market_ivs = np.array([iv for _, iv in valid_pts], dtype=float)
    ks = np.log(strikes_f / fwd)
    market_w = np.square(market_ivs / 100.0) * t_eff
    atm_w = float(np.median(market_w))

    x0 = np.array([max(1e-5, atm_w * 0.8), 0.15, -0.25, 0.0, 0.12], dtype=float)
    lower = np.array([-0.10, 1e-4, -0.95, -0.5, 0.01], dtype=float)
    upper = np.array([max(0.5, atm_w * 5.0), 3.0, 0.95, 0.5, 1.5], dtype=float)

    def _residuals(params: np.ndarray) -> np.ndarray:
        a_v, b_v, rho_v, m_v, sig_v = params
        pred_w = np.asarray(
            evaluate_raw_svi_total_variance(ks, a=a_v, b=b_v, rho=rho_v, m=m_v, sigma=sig_v),
            dtype=float,
        )
        # Soft non-negativity penalty for Durrleman butterfly/variance floor
        min_w = a_v + b_v * sig_v * math.sqrt(max(1e-6, 1.0 - rho_v * rho_v))
        penalty = max(0.0, 1e-5 - min_w) * 1000.0
        return np.append(pred_w - market_w, penalty)

    opt = least_squares(_residuals, x0, bounds=(lower, upper), max_nfev=300)
    a_v, b_v, rho_v, m_v, sig_v = [float(v) for v in opt.x]
    fitted_w = np.maximum(
        1e-6,
        np.asarray(evaluate_raw_svi_total_variance(ks, a=a_v, b=b_v, rho=rho_v, m=m_v, sigma=sig_v), dtype=float),
    )
    fitted_ivs = np.sqrt(fitted_w / t_eff) * 100.0
    rmse = float(np.sqrt(np.mean(np.square(fitted_ivs - market_ivs))))

    surface_map: dict[Decimal, float] = {}
    wing_mispricings: list[dict[str, Any]] = []
    for idx, (k_dec, m_iv) in enumerate(valid_pts):
        svi_iv = round(float(fitted_ivs[idx]), 2)
        surface_map[k_dec] = svi_iv
        diff_pts = round(float(m_iv - svi_iv), 2)
        k_log = float(ks[idx])
        if abs(k_log) >= 0.005 and abs(diff_pts) >= thresh:
            wing_side = "PUT_WING" if k_log < 0 else "CALL_WING"
            wing_mispricings.append(
                {
                    "strike_price": str(k_dec),
                    "log_moneyness": round(k_log, 4),
                    "wing": wing_side,
                    "market_iv_pct": round(m_iv, 2),
                    "svi_model_iv_pct": svi_iv,
                    "edge_pts": diff_pts,
                    "signal": "RICH_WING_SELL" if diff_pts > 0 else "CHEAP_WING_BUY",
                }
            )

    if rho_v <= -0.20:
        skew_sig = "PUT_SKEW_STEEP"
    elif rho_v >= 0.20:
        skew_sig = "CALL_SKEW_INVERTED"
    else:
        skew_sig = "BALANCED_SMILE"

    return SVIFitResult(
        expiry=expiry_label,
        forward_price=round(fwd, 2),
        t_years=round(t_eff, 6),
        params={
            "a": round(a_v, 6),
            "b": round(b_v, 6),
            "rho": round(rho_v, 4),
            "m": round(m_v, 4),
            "sigma": round(sig_v, 4),
        },
        rmse_iv_pct=round(rmse, 3),
        surface_iv_by_strike=surface_map,
        wing_mispricings=sorted(wing_mispricings, key=lambda x: abs(float(x["edge_pts"])), reverse=True),
        skew_signal=skew_sig,
        fit_ok=True,
    )
