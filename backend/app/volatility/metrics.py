from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

import numpy as np

from app.brokers.base import BrokerCandle


@dataclass(slots=True)
class VolatilitySummary:
    hv_20_pct: Decimal | None
    parkinson_hv_pct: Decimal | None
    atm_iv_pct: Decimal | None
    iv_percentile: Decimal | None
    iv_rank: Decimal | None
    expected_move_points: Decimal | None
    expected_move_pct: Decimal | None
    data_status: str


_BARS_PER_DAY_MAP: dict[str, int] = {
    "1m": 375,
    "3m": 125,
    "5m": 75,
    "15m": 25,
    "30m": 13,
    "60m": 7,
    "1D": 1,
}


def bars_per_day(timeframe: str) -> int:
    """Return approximate NSE cash/F&O bars per 375-minute trading session."""
    return _BARS_PER_DAY_MAP.get(timeframe, 1)


def compute_historical_volatility(
    candles: list[BrokerCandle],
    window: int = 20,
    *,
    timeframe: str = "1D",
) -> Decimal | None:
    """Annualized close-to-close realized volatility scaled by timeframe bars per session."""
    if len(candles) < window + 1:
        return None
    closes = np.array([float(c.close_price) for c in sorted(candles, key=lambda x: x.candle_ts_utc)], dtype=float)
    log_rets = np.diff(np.log(closes[-(window + 1) :]))
    if len(log_rets) < 2:
        return None
    std = float(np.std(log_rets, ddof=1))
    annualized_pct = std * math.sqrt(252.0 * bars_per_day(timeframe)) * 100.0
    return Decimal(str(round(annualized_pct, 4)))


def compute_parkinson_volatility(
    candles: list[BrokerCandle],
    window: int = 20,
    *,
    timeframe: str = "1D",
) -> Decimal | None:
    if len(candles) < window:
        return None
    sample = sorted(candles, key=lambda x: x.candle_ts_utc)[-window:]
    hl_sq = [
        math.log(float(c.high_price) / float(c.low_price)) ** 2
        for c in sample
        if c.low_price > Decimal("0") and c.high_price >= c.low_price
    ]
    if len(hl_sq) < 2:
        return None
    variance = sum(hl_sq) / (4.0 * len(hl_sq) * math.log(2.0))
    return Decimal(str(round(math.sqrt(variance) * math.sqrt(252.0 * bars_per_day(timeframe)) * 100.0, 4)))


def compute_iv_percentile_and_rank(
    current_iv_pct: float,
    historical_ivs_pct: list[float],
    min_history: int = 20,
) -> tuple[Decimal | None, Decimal | None, str]:
    """Return (iv_percentile, iv_rank, status). Never fabricates percentile if history is insufficient."""
    if len(historical_ivs_pct) < min_history:
        return None, None, "INSUFFICIENT_HISTORY"
    below = sum(1 for x in historical_ivs_pct if x <= current_iv_pct)
    ivp = (below / len(historical_ivs_pct)) * 100.0
    lo = min(historical_ivs_pct)
    hi = max(historical_ivs_pct)
    ivr = ((current_iv_pct - lo) / (hi - lo)) * 100.0 if hi > lo else 50.0
    return Decimal(str(round(ivp, 2))), Decimal(str(round(ivr, 2))), "VALID"


def compute_expected_move(
    *,
    spot_price: Decimal,
    atm_iv_pct: Decimal | None,
    time_to_expiry_years: float,
) -> tuple[Decimal | None, Decimal | None]:
    """1-SD expected move: S * sigma * sqrt(T)."""
    if atm_iv_pct is None or atm_iv_pct <= Decimal("0") or time_to_expiry_years <= 0:
        return None, None
    sigma = float(atm_iv_pct) / 100.0
    move_pct = sigma * math.sqrt(time_to_expiry_years) * 100.0
    move_pts = float(spot_price) * sigma * math.sqrt(time_to_expiry_years)
    return Decimal(str(round(move_pts, 2))), Decimal(str(round(move_pct, 4)))
