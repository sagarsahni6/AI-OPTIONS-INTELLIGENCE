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
    durrleman_min_g: float | None = None
    fit_reject_reason: str | None = None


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


def durrleman_g(
    k: np.ndarray,
    *,
    a: float,
    b: float,
    rho: float,
    m: float,
    sigma: float,
) -> np.ndarray:
    """Durrleman butterfly-arbitrage function g(k); a valid surface needs g(k) >= 0.

    g(k) = (1 - k*w'/(2w))^2 - (w'/2)^2 * (1/w + 1/4) + w''/2, with raw-SVI
    derivatives w' = b*(rho + (k-m)/sqrt((k-m)^2+sigma^2)) and
    w'' = b*sigma^2 / ((k-m)^2+sigma^2)^(3/2).
    """
    diff = k - m
    root = np.sqrt(diff * diff + sigma * sigma)
    w = a + b * (rho * diff + root)
    w_prime = b * (rho + diff / root)
    w_second = b * sigma * sigma / np.power(root, 3)
    with np.errstate(divide="ignore", invalid="ignore"):
        g = (
            np.square(1.0 - k * w_prime / (2.0 * w))
            - np.square(w_prime / 2.0) * (1.0 / w + 0.25)
            + w_second / 2.0
        )
    return np.where(w > 0, g, -np.inf)


# A fit is only tradeable evidence when it is arbitrage-free and actually
# tracks the market: RMSE above 1.5 IV points means the surface IVs would
# move POP/EV by more than the signal they claim to measure (audit H5).
SVI_MAX_RMSE_IV_PTS = 1.5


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

    x0 = np.array(
        [max(1e-5, atm_w * 0.8), min(0.15, max(1e-4, atm_w * 10.0)), -0.25, 0.0, 0.12], dtype=float
    )
    lower = np.array([-0.10, 1e-4, -0.95, -0.5, 0.01], dtype=float)
    upper = np.array([max(0.5, atm_w * 5.0), 3.0, 0.95, 0.5, 1.5], dtype=float)

    def _residuals(params: np.ndarray) -> np.ndarray:
        a_v, b_v, rho_v, m_v, sig_v = params
        pred_w = np.asarray(
            evaluate_raw_svi_total_variance(ks, a=a_v, b=b_v, rho=rho_v, m=m_v, sigma=sig_v),
            dtype=float,
        )
        # Strong penalty on the variance floor a + b*sigma*sqrt(1-rho^2) >= 0
        # (floor at 0, not an arbitrary epsilon: 1DTE total variance is
        # legitimately ~1e-5); post-fit hard gates reject any violation left.
        min_w = a_v + b_v * sig_v * math.sqrt(max(1e-6, 1.0 - rho_v * rho_v))
        penalty = max(0.0, -min_w) * 10000.0
        return np.append(pred_w - market_w, penalty)

    # Two starts (smile-shaped and near-flat): at 0DTE/1DTE total variance is
    # tiny and a single smile-shaped start strands the optimizer in a poor
    # local minimum that the gates below would have to reject.
    x0_flat = np.array([max(1e-6, atm_w), 1e-4, 0.0, 0.0, 0.05], dtype=float)
    candidates = [
        least_squares(_residuals, start, bounds=(lower, upper), max_nfev=300)
        for start in (x0, x0_flat)
    ]
    opt = min(candidates, key=lambda o: float(np.sum(np.square(o.fun))))
    a_v, b_v, rho_v, m_v, sig_v = [float(v) for v in opt.x]
    # No clamping: negative total variance is a rejected fit, not a surface
    # to be silently floored into tradeable IVs (audit H5).
    fitted_w = np.asarray(
        evaluate_raw_svi_total_variance(ks, a=a_v, b=b_v, rho=rho_v, m=m_v, sigma=sig_v), dtype=float
    )
    min_total_variance = a_v + b_v * sig_v * math.sqrt(max(0.0, 1.0 - rho_v * rho_v))
    grid = np.linspace(float(np.min(ks)) - 0.05, float(np.max(ks)) + 0.05, 201)
    grid_w = np.asarray(
        evaluate_raw_svi_total_variance(grid, a=a_v, b=b_v, rho=rho_v, m=m_v, sigma=sig_v), dtype=float
    )
    min_g = float(np.min(durrleman_g(grid, a=a_v, b=b_v, rho=rho_v, m=m_v, sigma=sig_v)))

    reject_reason: str | None = None
    if min_total_variance < 0.0 or bool(np.any(fitted_w <= 0.0)) or bool(np.any(grid_w <= 0.0)):
        reject_reason = "NEGATIVE_TOTAL_VARIANCE"
    elif min_g < -1e-9:
        reject_reason = "DURRLEMAN_BUTTERFLY_ARBITRAGE"

    if reject_reason is not None:
        # Fall back to raw market IVs: consumers gate on fit_ok, and the
        # surface map must not present arbitrageable model IVs as data.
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
            rmse_iv_pct=0.0,
            surface_iv_by_strike={k: round(iv, 4) for k, iv in valid_pts},
            wing_mispricings=[],
            skew_signal="UNAVAILABLE_FIT_REJECTED",
            fit_ok=False,
            durrleman_min_g=round(min_g, 6) if math.isfinite(min_g) else None,
            fit_reject_reason=reject_reason,
        )

    fitted_ivs = np.sqrt(fitted_w / t_eff) * 100.0
    rmse = float(np.sqrt(np.mean(np.square(fitted_ivs - market_ivs))))

    params_out = {
        "a": round(a_v, 6),
        "b": round(b_v, 6),
        "rho": round(rho_v, 4),
        "m": round(m_v, 4),
        "sigma": round(sig_v, 4),
    }
    if rmse > SVI_MAX_RMSE_IV_PTS:
        return SVIFitResult(
            expiry=expiry_label,
            forward_price=round(fwd, 2),
            t_years=round(t_eff, 6),
            params=params_out,
            rmse_iv_pct=round(rmse, 3),
            surface_iv_by_strike={k: round(iv, 4) for k, iv in valid_pts},
            wing_mispricings=[],
            skew_signal="UNAVAILABLE_FIT_REJECTED",
            fit_ok=False,
            durrleman_min_g=round(min_g, 6) if math.isfinite(min_g) else None,
            fit_reject_reason="RMSE_EXCEEDED",
        )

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
        params=params_out,
        rmse_iv_pct=round(rmse, 3),
        surface_iv_by_strike=surface_map,
        wing_mispricings=sorted(wing_mispricings, key=lambda x: abs(float(x["edge_pts"])), reverse=True),
        skew_signal=skew_sig,
        fit_ok=True,
        durrleman_min_g=round(min_g, 6) if math.isfinite(min_g) else None,
        fit_reject_reason=None,
    )
