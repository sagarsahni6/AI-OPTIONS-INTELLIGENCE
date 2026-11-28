from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd

from app.brokers.base import BrokerCandle
from app.core.config import DataProvenance
from app.core.time_utils import IST, UTC, to_ist

TIMEFRAME_MINUTES = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "1D": 1440,
}


def aggregate_candles(candles: list[BrokerCandle], target_timeframe: str) -> list[BrokerCandle]:
    """Aggregate lower-timeframe candles into NSE-session-aligned higher timeframes."""
    if not candles or target_timeframe not in TIMEFRAME_MINUTES:
        return candles
    if target_timeframe == "1m":
        return sorted(candles, key=lambda c: c.candle_ts_utc)

    step = TIMEFRAME_MINUTES[target_timeframe]
    sorted_bars = sorted(candles, key=lambda c: c.candle_ts_utc)

    buckets: dict[datetime, list[BrokerCandle]] = {}
    for bar in sorted_bars:
        dt_ist = to_ist(bar.candle_ts_utc)
        if target_timeframe == "1D":
            bucket_ist = datetime.combine(dt_ist.date(), time(9, 15), tzinfo=IST)
        else:
            session_open = datetime.combine(dt_ist.date(), time(9, 15), tzinfo=IST)
            if dt_ist < session_open:
                bucket_ist = dt_ist.replace(second=0, microsecond=0)
            else:
                minutes_since_open = int((dt_ist - session_open).total_seconds() // 60)
                bucket_idx = minutes_since_open // step
                bucket_ist = session_open + timedelta(minutes=bucket_idx * step)
        bucket_utc = bucket_ist.astimezone(UTC)
        buckets.setdefault(bucket_utc, []).append(bar)

    aggregated: list[BrokerCandle] = []
    for ts_utc in sorted(buckets.keys()):
        group = buckets[ts_utc]
        prov = (
            group[-1].provenance if all(g.provenance == group[0].provenance for g in group) else DataProvenance.DELAYED
        )
        aggregated.append(
            BrokerCandle(
                candle_ts_utc=ts_utc,
                open_price=group[0].open_price,
                high_price=max(g.high_price for g in group),
                low_price=min(g.low_price for g in group),
                close_price=group[-1].close_price,
                volume=sum(g.volume for g in group),
                open_interest=group[-1].open_interest,
                provenance=prov,
            )
        )
    return aggregated


def compute_ema_series(values: np.ndarray, period: int) -> np.ndarray:
    """Standard EMA seeded with first value / SMA matching pandas ewm(adjust=False)."""
    if len(values) == 0:
        return np.array([], dtype=float)
    series = pd.Series(values, dtype="float64")
    return np.asarray(series.ewm(span=period, adjust=False).mean().to_numpy(), dtype=float)


def compute_rsi_wilder(closes: np.ndarray, period: int = 14) -> np.ndarray:
    """Wilder's smoothed RSI returning NaN until period bars are available."""
    n = len(closes)
    out = np.full(n, np.nan, dtype=float)
    if n <= period:
        return out

    deltas = np.diff(closes)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)

    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))

    if avg_loss == 0.0:
        out[period] = 100.0 if avg_gain > 0 else 50.0
    else:
        rs = avg_gain / avg_loss
        out[period] = 100.0 - (100.0 / (1.0 + rs))

    for idx in range(period + 1, n):
        gain = gains[idx - 1]
        loss = losses[idx - 1]
        avg_gain = ((avg_gain * (period - 1)) + gain) / period
        avg_loss = ((avg_loss * (period - 1)) + loss) / period
        if avg_loss == 0.0:
            out[idx] = 100.0 if avg_gain > 0 else 50.0
        else:
            rs = avg_gain / avg_loss
            out[idx] = 100.0 - (100.0 / (1.0 + rs))
    return out


def compute_atr_wilder(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(closes)
    out = np.full(n, np.nan, dtype=float)
    if n < 2:
        return out

    prev_close = np.roll(closes, 1)
    prev_close[0] = closes[0]
    tr = np.maximum(
        highs - lows,
        np.maximum(np.abs(highs - prev_close), np.abs(lows - prev_close)),
    )
    if n < period:
        return out
    atr = float(np.mean(tr[:period]))
    out[period - 1] = atr
    for i in range(period, n):
        atr = ((atr * (period - 1)) + tr[i]) / period
        out[i] = atr
    return out


def compute_adx(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, period: int = 14) -> float | None:
    n = len(closes)
    if n < period * 2:
        return None
    up_move = highs[1:] - highs[:-1]
    down_move = lows[:-1] - lows[1:]
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    tr = np.maximum(
        highs[1:] - lows[1:],
        np.maximum(np.abs(highs[1:] - closes[:-1]), np.abs(lows[1:] - closes[:-1])),
    )
    atr_s = pd.Series(tr).ewm(alpha=1 / period, adjust=False).mean()
    plus_di = 100.0 * (pd.Series(plus_dm).ewm(alpha=1 / period, adjust=False).mean() / atr_s.replace(0, np.nan))
    minus_di = 100.0 * (pd.Series(minus_dm).ewm(alpha=1 / period, adjust=False).mean() / atr_s.replace(0, np.nan))
    dx = 100.0 * (np.abs(plus_di - minus_di) / (plus_di + minus_di).replace(0, np.nan))
    adx_series = dx.ewm(alpha=1 / period, adjust=False).mean()
    val = adx_series.iloc[-1]
    return float(round(val, 4)) if np.isfinite(val) else None


@dataclass(slots=True)
class IndicatorBundle:
    timeframe: str
    candle_count: int
    latest_ts_utc: datetime | None
    latest_close: Decimal | None
    ema_9: Decimal | None
    ema_20: Decimal | None
    ema_50: Decimal | None
    vwap: Decimal | None
    rsi_14: Decimal | None
    macd: Decimal | None
    macd_signal: Decimal | None
    macd_histogram: Decimal | None
    atr_14: Decimal | None
    adx_14: Decimal | None
    bb_upper: Decimal | None
    bb_middle: Decimal | None
    bb_lower: Decimal | None
    volume_ratio: Decimal | None
    swing_highs: list[Decimal]
    swing_lows: list[Decimal]
    support_levels: list[Decimal]
    resistance_levels: list[Decimal]
    breakout_signal: str
    series: dict[str, list[dict[str, Any]]]


def _to_dec(val: float, places: str = "0.0001") -> Decimal | None:
    if not np.isfinite(val):
        return None
    return Decimal(str(val)).quantize(Decimal(places))


def calculate_indicators(candles: list[BrokerCandle], timeframe: str = "5m") -> IndicatorBundle:
    """Compute full technical indicator suite from ordered candles."""
    bars = sorted(candles, key=lambda c: c.candle_ts_utc)
    if not bars:
        return IndicatorBundle(
            timeframe=timeframe,
            candle_count=0,
            latest_ts_utc=None,
            latest_close=None,
            ema_9=None,
            ema_20=None,
            ema_50=None,
            vwap=None,
            rsi_14=None,
            macd=None,
            macd_signal=None,
            macd_histogram=None,
            atr_14=None,
            adx_14=None,
            bb_upper=None,
            bb_middle=None,
            bb_lower=None,
            volume_ratio=None,
            swing_highs=[],
            swing_lows=[],
            support_levels=[],
            resistance_levels=[],
            breakout_signal="NONE",
            series={"ema9": [], "ema20": [], "vwap": []},
        )

    opens = np.array([float(b.open_price) for b in bars], dtype=float)
    highs = np.array([float(b.high_price) for b in bars], dtype=float)
    lows = np.array([float(b.low_price) for b in bars], dtype=float)
    closes = np.array([float(b.close_price) for b in bars], dtype=float)
    volumes = np.array([float(b.volume) for b in bars], dtype=float)

    ema9_arr = compute_ema_series(closes, 9)
    ema20_arr = compute_ema_series(closes, 20)
    ema50_arr = compute_ema_series(closes, 50)

    # Session-anchored VWAP (resets per IST date)
    typical = (highs + lows + closes) / 3.0
    vwap_arr = np.full(len(bars), np.nan, dtype=float)
    cum_pv = 0.0
    cum_v = 0.0
    last_ist_date = None
    for idx, bar in enumerate(bars):
        ist_date = to_ist(bar.candle_ts_utc).date()
        if ist_date != last_ist_date:
            cum_pv = 0.0
            cum_v = 0.0
            last_ist_date = ist_date
        cum_pv += typical[idx] * volumes[idx]
        cum_v += volumes[idx]
        vwap_arr[idx] = (cum_pv / cum_v) if cum_v > 0 else closes[idx]

    rsi_arr = compute_rsi_wilder(closes, 14)
    atr_arr = compute_atr_wilder(highs, lows, closes, 14)
    adx_val = compute_adx(highs, lows, closes, 14)

    ema12 = compute_ema_series(closes, 12)
    ema26 = compute_ema_series(closes, 26)
    macd_line = ema12 - ema26
    macd_signal = compute_ema_series(macd_line, 9)
    macd_hist = macd_line - macd_signal

    close_series = pd.Series(closes)
    bb_mid = close_series.rolling(20).mean().to_numpy()
    bb_std = close_series.rolling(20).std(ddof=0).to_numpy()
    bb_upper = bb_mid + 2.0 * bb_std
    bb_lower = bb_mid - 2.0 * bb_std

    vol_sma = float(np.mean(volumes[-20:])) if len(volumes) >= 5 else float(np.mean(volumes))
    vol_ratio = (volumes[-1] / vol_sma) if vol_sma > 0 else 1.0

    # Swing highs & lows (window k=2)
    swing_highs: list[Decimal] = []
    swing_lows: list[Decimal] = []
    for i in range(2, len(bars) - 2):
        if highs[i] > highs[i - 1] and highs[i] > highs[i - 2] and highs[i] > highs[i + 1] and highs[i] > highs[i + 2]:
            swing_highs.append(Decimal(str(round(highs[i], 2))))
        if lows[i] < lows[i - 1] and lows[i] < lows[i - 2] and lows[i] < lows[i + 1] and lows[i] < lows[i + 2]:
            swing_lows.append(Decimal(str(round(lows[i], 2))))

    resistance_levels = sorted(set(swing_highs[-5:]))
    support_levels = sorted(set(swing_lows[-5:]))

    # Simple deterministic breakout/retest check
    breakout_signal = "NONE"
    if len(bars) >= 10:
        recent_high = float(np.max(highs[-10:-1]))
        recent_low = float(np.min(lows[-10:-1]))
        if closes[-1] > recent_high and opens[-1] <= recent_high:
            breakout_signal = "BULLISH_BREAKOUT"
        elif closes[-1] < recent_low and opens[-1] >= recent_low:
            breakout_signal = "BEARISH_BREAKDOWN"
        elif resistance_levels and abs(closes[-1] - float(resistance_levels[-1])) / closes[-1] < 0.0015:
            breakout_signal = "RESISTANCE_RETEST"
        elif support_levels and abs(closes[-1] - float(support_levels[0])) / closes[-1] < 0.0015:
            breakout_signal = "SUPPORT_RETEST"

    series_ema9 = [
        {"time": bars[i].candle_ts_utc.isoformat(), "value": round(float(ema9_arr[i]), 2)}
        for i in range(len(bars))
        if np.isfinite(ema9_arr[i])
    ]
    series_ema20 = [
        {"time": bars[i].candle_ts_utc.isoformat(), "value": round(float(ema20_arr[i]), 2)}
        for i in range(len(bars))
        if np.isfinite(ema20_arr[i])
    ]
    series_vwap = [
        {"time": bars[i].candle_ts_utc.isoformat(), "value": round(float(vwap_arr[i]), 2)}
        for i in range(len(bars))
        if np.isfinite(vwap_arr[i])
    ]

    return IndicatorBundle(
        timeframe=timeframe,
        candle_count=len(bars),
        latest_ts_utc=bars[-1].candle_ts_utc,
        latest_close=bars[-1].close_price,
        ema_9=_to_dec(float(ema9_arr[-1]), "0.01"),
        ema_20=_to_dec(float(ema20_arr[-1]), "0.01"),
        ema_50=_to_dec(float(ema50_arr[-1]), "0.01") if len(bars) >= 50 else None,
        vwap=_to_dec(float(vwap_arr[-1]), "0.01"),
        rsi_14=_to_dec(float(rsi_arr[-1]), "0.01"),
        macd=_to_dec(float(macd_line[-1]), "0.0001"),
        macd_signal=_to_dec(float(macd_signal[-1]), "0.0001"),
        macd_histogram=_to_dec(float(macd_hist[-1]), "0.0001"),
        atr_14=_to_dec(float(atr_arr[-1]), "0.01"),
        adx_14=Decimal(str(adx_val)).quantize(Decimal("0.01")) if adx_val is not None else None,
        bb_upper=_to_dec(float(bb_upper[-1]), "0.01"),
        bb_middle=_to_dec(float(bb_mid[-1]), "0.01"),
        bb_lower=_to_dec(float(bb_lower[-1]), "0.01"),
        volume_ratio=_to_dec(vol_ratio, "0.01"),
        swing_highs=swing_highs[-5:],
        swing_lows=swing_lows[-5:],
        support_levels=support_levels,
        resistance_levels=resistance_levels,
        breakout_signal=breakout_signal,
        series={"ema9": series_ema9, "ema20": series_ema20, "vwap": series_vwap},
    )
