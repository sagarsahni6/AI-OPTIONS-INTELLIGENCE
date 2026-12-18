"""Weekly (1W) + Daily (1D) Multi-Timeframe confluence analyzer for Equity Delivery."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from app.brokers.base import BrokerCandle
from app.indicators.engine import compute_ema_series, compute_rsi_wilder


@dataclass(frozen=True)
class MTFAnalysis:
    weekly_bias: str  # BULLISH | NEUTRAL | BEARISH
    alignment_label: str  # WEEKLY_DAILY_ALIGNED | WEEKLY_PULLBACK | COUNTER_TREND
    mtf_score: float  # 0..100
    weekly_close: float
    weekly_ema10: float
    weekly_ema30: float
    weekly_rsi14: float
    weekly_breakout_10w: bool
    observations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "weekly_bias": self.weekly_bias,
            "alignment_label": self.alignment_label,
            "mtf_score": round(self.mtf_score, 2),
            "weekly_close": round(self.weekly_close, 2),
            "weekly_ema10": round(self.weekly_ema10, 2),
            "weekly_ema30": round(self.weekly_ema30, 2),
            "weekly_rsi14": round(self.weekly_rsi14, 1),
            "weekly_breakout_10w": self.weekly_breakout_10w,
            "observations": list(self.observations),
        }


def resample_daily_to_weekly(daily_bars: list[BrokerCandle]) -> list[dict[str, float]]:
    """Aggregate sorted 1D bars into ISO week OHLCV dictionaries."""
    if not daily_bars:
        return []
    ordered = sorted(daily_bars, key=lambda c: c.candle_ts_utc)
    buckets: dict[tuple[int, int], list[BrokerCandle]] = {}
    for bar in ordered:
        iso = bar.candle_ts_utc.isocalendar()
        key = (int(iso.year), int(iso.week))
        buckets.setdefault(key, []).append(bar)

    weekly: list[dict[str, float]] = []
    for key in sorted(buckets.keys()):
        grp = buckets[key]
        weekly.append(
            {
                "open": float(grp[0].open_price),
                "high": max(float(b.high_price) for b in grp),
                "low": min(float(b.low_price) for b in grp),
                "close": float(grp[-1].close_price),
                "volume": float(sum(int(b.volume or 0) for b in grp)),
            }
        )
    return weekly


def analyze_weekly_daily_mtf(
    daily_bars: list[BrokerCandle],
    *,
    daily_price: float | None = None,
    daily_ema20: float | None = None,
) -> MTFAnalysis:
    """Evaluate Weekly trend structure & alignment against Daily setup."""
    weekly = resample_daily_to_weekly(daily_bars)
    if len(weekly) < 8:
        px = float(daily_price or (daily_bars[-1].close_price if daily_bars else 0.0))
        return MTFAnalysis(
            weekly_bias="NEUTRAL",
            alignment_label="WEEKLY_PULLBACK",
            mtf_score=58.0,
            weekly_close=px,
            weekly_ema10=px,
            weekly_ema30=px,
            weekly_rsi14=50.0,
            weekly_breakout_10w=False,
            observations=["Insufficient weekly history (<8w); using neutral MTF baseline."],
        )

    closes = np.array([w["close"] for w in weekly], dtype=float)
    highs = np.array([w["high"] for w in weekly], dtype=float)
    ema10_arr = compute_ema_series(closes, min(10, len(closes)))
    ema30_arr = compute_ema_series(closes, min(30, len(closes)))
    rsi14_arr = compute_rsi_wilder(closes, period=min(14, max(4, len(closes) - 1)))

    w_close = float(closes[-1])
    w_ema10 = float(ema10_arr[-1])
    w_ema30 = float(ema30_arr[-1])
    w_rsi = float(rsi14_arr[-1]) if len(rsi14_arr) else 50.0
    prior_10w_high = float(np.max(highs[-11:-1])) if len(highs) >= 11 else float(np.max(highs[:-1]))
    weekly_breakout = w_close > prior_10w_high

    score = 48.0
    obs: list[str] = []
    if w_close > w_ema10 > w_ema30:
        score += 24.0
        obs.append(f"Weekly uptrend intact: Close ₹{w_close:.1f} > W-EMA10 ₹{w_ema10:.1f} > W-EMA30 ₹{w_ema30:.1f}")
    elif w_close > w_ema30:
        score += 12.0
        obs.append(f"Above Weekly 30-EMA (₹{w_ema30:.1f}); medium-term base supportive.")
    else:
        score -= 16.0
        obs.append(f"Below Weekly 30-EMA (₹{w_ema30:.1f}) — weekly trend remains weak.")

    if 52.0 <= w_rsi <= 74.0:
        score += 12.0
        obs.append(f"Healthy Weekly RSI ({w_rsi:.1f}) with expansion room.")
    elif w_rsi > 78.0:
        score -= 6.0
        obs.append(f"Weekly RSI stretched ({w_rsi:.1f}) — watch trailing stop discipline.")
    elif w_rsi < 42.0:
        score -= 10.0

    if weekly_breakout:
        score += 12.0
        obs.append("10-week range breakout confirmed on weekly close.")

    mtf_score = max(5.0, min(98.0, score))
    if w_close > w_ema10 >= w_ema30 * 0.98 and w_rsi >= 50.0:
        weekly_bias = "BULLISH"
    elif w_close < w_ema30 and w_rsi < 46.0:
        weekly_bias = "BEARISH"
    else:
        weekly_bias = "NEUTRAL"

    d_px = float(daily_price or w_close)
    d_ema = float(daily_ema20 or w_ema10)
    if weekly_bias == "BULLISH" and d_px >= d_ema * 0.99:
        alignment = "WEEKLY_DAILY_ALIGNED"
    elif weekly_bias in {"BULLISH", "NEUTRAL"} and d_px < d_ema:
        alignment = "WEEKLY_PULLBACK"
    else:
        alignment = "COUNTER_TREND"

    return MTFAnalysis(
        weekly_bias=weekly_bias,
        alignment_label=alignment,
        mtf_score=round(mtf_score, 2),
        weekly_close=round(w_close, 2),
        weekly_ema10=round(w_ema10, 2),
        weekly_ema30=round(w_ema30, 2),
        weekly_rsi14=round(w_rsi, 1),
        weekly_breakout_10w=weekly_breakout,
        observations=obs,
    )
