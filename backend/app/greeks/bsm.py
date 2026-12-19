from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal

from app.core.time_utils import IST, UTC, to_utc, utc_now

_INV_SQRT_2 = 1.0 / math.sqrt(2.0)
_INV_SQRT_2PI = 1.0 / math.sqrt(2.0 * math.pi)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x * _INV_SQRT_2))


def _norm_pdf(x: float) -> float:
    return _INV_SQRT_2PI * math.exp(-0.5 * x * x)

DEFAULT_RISK_FREE_RATE = 0.068  # India 91-day T-bill baseline
DEFAULT_DIVIDEND_YIELD = 0.0

BSM_LIMITATIONS_NOTE = (
    "Black-Scholes-Merton European model (ACT/365). NSE index & stock options settle "
    "European-style; stock dividends, discrete repo/futures basis, and wide bid-ask "
    "spreads on deep OTM/ITM or 0-DTE contracts may cause theoretical vs market divergence."
)


@dataclass(slots=True)
class GreeksResult:
    theoretical_price: Decimal
    delta: Decimal
    gamma: Decimal
    theta_per_day: Decimal
    vega_per_1pct: Decimal
    rho_per_1pct: Decimal
    implied_volatility: Decimal | None
    time_to_expiry_years: Decimal
    prob_itm: Decimal = Decimal("0.0000")
    pricing_model: str = "BSM_EUROPEAN"
    iv_status: str = "VALID"
    assumptions_note: str = BSM_LIMITATIONS_NOTE


def compute_synthetic_forward(
    *,
    spot: float,
    strike: float,
    call_price: float,
    put_price: float,
    t_years: float,
    rate: float = DEFAULT_RISK_FREE_RATE,
) -> float | None:
    """Put-call parity implied forward F = K + exp(rT) * (C - P).

    Returns ``None`` when parity cannot be trusted (non-positive inputs,
    non-positive forward, or >15% deviation from spot) instead of silently
    substituting spot — a broken parity read must stay visible as missing
    data (audit H3/M11), never masquerade as a measured flat basis.
    """
    if t_years <= 1e-8 or spot <= 0 or strike <= 0 or call_price <= 0 or put_price <= 0:
        return None
    forward = strike + math.exp(rate * t_years) * (call_price - put_price)
    if forward <= 0 or abs(forward - spot) / max(spot, 1.0) > 0.15:
        return None
    return forward


def implied_carry_yield(
    *,
    spot: float,
    forward: float,
    t_years: float,
    rate: float = DEFAULT_RISK_FREE_RATE,
) -> float:
    """Convert synthetic forward F into continuous dividend/basis yield q = r - ln(F/S)/T.

    The |q| cap shrinks linearly toward 0 as T -> 0 (full ±0.25 only from
    7 days out): at 1-day TTE a 0.1% forward error implies |q| ~ 0.30, so a
    fixed ±0.25 clamp lets parity noise shift every strike's Greeks (H3).
    """
    if t_years <= 1e-6 or spot <= 0 or forward <= 0:
        return DEFAULT_DIVIDEND_YIELD
    q = rate - math.log(forward / spot) / t_years
    cap = 0.25 * min(1.0, t_years / (7.0 / 365.0))
    return max(-cap, min(cap, q))


def compute_prob_itm(
    *,
    spot: float,
    strike: float,
    t_years: float,
    volatility: float,
    option_type: str,
    rate: float = DEFAULT_RISK_FREE_RATE,
    dividend_yield: float = DEFAULT_DIVIDEND_YIELD,
) -> float:
    """Compute risk-neutral probability of expiring ITM: N(d2) for CE, N(-d2) for PE."""
    is_call = option_type.upper() in {"CE", "CALL"}
    if t_years <= 1e-8 or volatility <= 1e-8:
        if is_call:
            return 1.0 if spot > strike else 0.0
        return 1.0 if strike > spot else 0.0
    sqrt_t = math.sqrt(t_years)
    d2 = (
        math.log(spot / strike) + (rate - dividend_yield - 0.5 * volatility * volatility) * t_years
    ) / (volatility * sqrt_t)
    return _norm_cdf(d2) if is_call else _norm_cdf(-d2)


def time_to_expiry_years(expiry_date: date, as_of_utc: datetime | None = None) -> float:
    """Compute exact time to NSE 15:30 IST expiry in ACT/365 years."""
    now_utc = to_utc(as_of_utc or utc_now())
    expiry_ist = datetime.combine(expiry_date, time(15, 30, 0), tzinfo=IST)
    expiry_utc = expiry_ist.astimezone(UTC)
    seconds = max(0.0, (expiry_utc - now_utc).total_seconds())
    return seconds / (365.0 * 86400.0)


def bsm_price_and_greeks(
    *,
    spot: float,
    strike: float,
    t_years: float,
    volatility: float,
    option_type: str,
    rate: float = DEFAULT_RISK_FREE_RATE,
    dividend_yield: float = DEFAULT_DIVIDEND_YIELD,
) -> tuple[float, float, float, float, float, float]:
    """Return (price, delta, gamma, theta_per_day, vega_per_1pct, rho_per_1pct)."""
    opt = option_type.upper()
    if opt not in {"CE", "PE", "CALL", "PUT"}:
        raise ValueError(f"Unsupported option_type: {option_type}")
    is_call = opt in {"CE", "CALL"}

    if spot <= 0 or strike <= 0:
        raise ValueError("Spot and strike must be strictly positive")

    if t_years <= 1e-8 or volatility <= 1e-8:
        intrinsic = max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
        delta = (1.0 if spot > strike else 0.0) if is_call else (-1.0 if strike > spot else 0.0)
        return intrinsic, delta, 0.0, 0.0, 0.0, 0.0

    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (rate - dividend_yield + 0.5 * volatility * volatility) * t_years) / (
        volatility * sqrt_t
    )
    d2 = d1 - volatility * sqrt_t

    disc_q = math.exp(-dividend_yield * t_years)
    disc_r = math.exp(-rate * t_years)
    pdf_d1 = _norm_pdf(d1)

    if is_call:
        cdf_d1 = _norm_cdf(d1)
        cdf_d2 = _norm_cdf(d2)
        price = spot * disc_q * cdf_d1 - strike * disc_r * cdf_d2
        delta = disc_q * cdf_d1
        theta_annual = (
            -(spot * disc_q * pdf_d1 * volatility) / (2.0 * sqrt_t)
            - rate * strike * disc_r * cdf_d2
            + dividend_yield * spot * disc_q * cdf_d1
        )
        rho_annual = strike * t_years * disc_r * cdf_d2
    else:
        cdf_d1 = _norm_cdf(d1)
        cdf_neg_d1 = _norm_cdf(-d1)
        cdf_neg_d2 = _norm_cdf(-d2)
        price = strike * disc_r * cdf_neg_d2 - spot * disc_q * cdf_neg_d1
        delta = disc_q * (cdf_d1 - 1.0)
        theta_annual = (
            -(spot * disc_q * pdf_d1 * volatility) / (2.0 * sqrt_t)
            + rate * strike * disc_r * cdf_neg_d2
            - dividend_yield * spot * disc_q * cdf_neg_d1
        )
        rho_annual = -strike * t_years * disc_r * cdf_neg_d2

    gamma = (disc_q * pdf_d1) / (spot * volatility * sqrt_t)
    vega_annual = spot * disc_q * pdf_d1 * sqrt_t

    return price, delta, gamma, theta_annual / 365.0, vega_annual / 100.0, rho_annual / 100.0


def solve_implied_volatility(
    *,
    market_price: float,
    spot: float,
    strike: float,
    t_years: float,
    option_type: str,
    rate: float = DEFAULT_RISK_FREE_RATE,
    dividend_yield: float = DEFAULT_DIVIDEND_YIELD,
) -> tuple[float | None, str]:
    """Invert BSM price for Implied Volatility (annualized decimal, e.g. 0.145 = 14.5%)."""
    if t_years <= 1e-6:
        return None, "EXPIRED_OR_ZERO_TTE"
    if market_price <= 0 or spot <= 0 or strike <= 0:
        return None, "NON_POSITIVE_INPUT"

    is_call = option_type.upper() in {"CE", "CALL"}
    disc_q = math.exp(-dividend_yield * t_years)
    disc_r = math.exp(-rate * t_years)
    lower_bound = max(0.0, spot * disc_q - strike * disc_r) if is_call else max(0.0, strike * disc_r - spot * disc_q)
    upper_bound = spot * disc_q if is_call else strike * disc_r

    # Half a tick (0.025) of tolerance: exchange prices are tick-rounded
    # (0.05), so a deep-ITM quote a tick below discounted intrinsic is a
    # rounding artefact with IV ~ 0, not an arbitrage violation (M13).
    if market_price < lower_bound - 0.025:
        return None, "BELOW_NO_ARBITRAGE_BOUND"
    if market_price >= upper_bound:
        return None, "ABOVE_UPPER_BOUND"
    target_price = max(market_price, lower_bound)

    def objective(sigma: float) -> float:
        p, *_ = bsm_price_and_greeks(
            spot=spot,
            strike=strike,
            t_years=t_years,
            volatility=sigma,
            option_type=option_type,
            rate=rate,
            dividend_yield=dividend_yield,
        )
        return p - target_price

    # Clamp bracket endpoints: a price at/below the minimum-vol model price
    # carries no measurable time value (IV ~ 0); a price above the max-vol
    # model price cannot be inverted honestly.
    if objective(1e-4) >= 0.0:
        return 1e-4, "VALID"
    if objective(5.0) <= 0.0:
        return None, "SOLVER_DID_NOT_BRACKET"

    try:
        from scipy.optimize import brentq

        iv = float(brentq(objective, 1e-4, 5.0, xtol=1e-6, maxiter=100))
        return iv, "VALID"
    except ValueError:
        return None, "SOLVER_DID_NOT_BRACKET"


def compute_option_greeks(
    *,
    spot_price: Decimal,
    strike_price: Decimal,
    expiry_date: date,
    option_type: str,
    market_price: Decimal | None = None,
    fallback_iv: float = 0.16,
    as_of_utc: datetime | None = None,
    rate: float = DEFAULT_RISK_FREE_RATE,
    forward_price: Decimal | None = None,
) -> GreeksResult:
    """Compute validated Greeks, IV, and ITM probability from market price (forward-adjusted when available)."""
    spot_f = float(spot_price)
    strike_f = float(strike_price)
    t_years = time_to_expiry_years(expiry_date, as_of_utc=as_of_utc)
    div_yield = (
        implied_carry_yield(spot=spot_f, forward=float(forward_price), t_years=t_years, rate=rate)
        if forward_price is not None and forward_price > Decimal("0")
        else DEFAULT_DIVIDEND_YIELD
    )

    solved_iv: float | None = None
    iv_status = "FALLBACK_IV_USED"
    if market_price is not None and market_price > Decimal("0"):
        solved_iv, iv_status = solve_implied_volatility(
            market_price=float(market_price),
            spot=spot_f,
            strike=strike_f,
            t_years=t_years,
            option_type=option_type,
            rate=rate,
            dividend_yield=div_yield,
        )

    vol_used = solved_iv if solved_iv is not None else fallback_iv
    price, delta, gamma, theta, vega, rho = bsm_price_and_greeks(
        spot=spot_f,
        strike=strike_f,
        t_years=t_years,
        volatility=vol_used,
        option_type=option_type,
        rate=rate,
        dividend_yield=div_yield,
    )
    p_itm = compute_prob_itm(
        spot=spot_f,
        strike=strike_f,
        t_years=t_years,
        volatility=vol_used,
        option_type=option_type,
        rate=rate,
        dividend_yield=div_yield,
    )

    return GreeksResult(
        theoretical_price=Decimal(str(round(price, 4))),
        delta=Decimal(str(round(delta, 6))),
        gamma=Decimal(str(round(gamma, 6))),
        theta_per_day=Decimal(str(round(theta, 6))),
        vega_per_1pct=Decimal(str(round(vega, 6))),
        rho_per_1pct=Decimal(str(round(rho, 6))),
        implied_volatility=Decimal(str(round(solved_iv * 100.0, 4))) if solved_iv is not None else None,
        time_to_expiry_years=Decimal(str(round(t_years, 6))),
        prob_itm=Decimal(str(round(p_itm, 4))),
        pricing_model="BSM_FORWARD_ADJUSTED" if forward_price is not None else "BSM_EUROPEAN",
        iv_status=iv_status,
    )
