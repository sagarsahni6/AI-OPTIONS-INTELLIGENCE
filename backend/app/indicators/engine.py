from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd

from app.brokers.base import BrokerCandle
from app.core.config import DataProvenance
from app.core.time_utils import IST, NSE_MARKET_CLOSE, UTC, to_ist, to_utc, utc_now

TIMEFRAME_MINUTES = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "1D": 1440,
}


def split_closed_and_forming_bars(
    candles: list[BrokerCandle],
    timeframe: str = "5m",
    *,
    now_utc: datetime | None = None,
) -> tuple[list[BrokerCandle], BrokerCandle | None]:
    """Separate confirmed closed bars from an open/incomplete forming bar for strict signal discipline."""
    bars = sorted(candles, key=lambda c: c.candle_ts_utc)
    if not bars:
        return [], None
    last = bars[-1]
    ref_utc = to_utc(now_utc or utc_now())
    if timeframe == "1D":
        bar_ist = to_ist(last.candle_ts_utc)
        ref_ist = to_ist(ref_utc)
        is_forming = bar_ist.date() == ref_ist.date() and ref_ist.time() < NSE_MARKET_CLOSE
    else:
        step_mins = TIMEFRAME_MINUTES.get(timeframe, 5)
        bar_start = to_utc(last.candle_ts_utc)
        bar_end = bar_start + timedelta(minutes=step_mins)
        is_forming = bar_start <= ref_utc < bar_end
    if is_forming:
        return bars[:-1], last
    return bars, None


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


def compute_adx_bundle(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    period: int = 14,
) -> tuple[float | None, float | None, float | None, bool | None]:
    """Compute Wilder ADX(14), +DI(14), -DI(14), and 3-bar ADX rising slope."""
    n = len(closes)
    if n < period * 2:
        return None, None, None, None
    up_move = highs[1:] - highs[:-1]
    down_move = lows[:-1] - lows[1:]
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    tr = np.maximum(
        highs[1:] - lows[1:],
        np.maximum(np.abs(highs[1:] - closes[:-1]), np.abs(lows[1:] - closes[:-1])),
    )
    atr_s = pd.Series(tr).ewm(alpha=1 / period, adjust=False).mean()
    plus_di_s = 100.0 * (pd.Series(plus_dm).ewm(alpha=1 / period, adjust=False).mean() / atr_s.replace(0, np.nan))
    minus_di_s = 100.0 * (pd.Series(minus_dm).ewm(alpha=1 / period, adjust=False).mean() / atr_s.replace(0, np.nan))
    dx = 100.0 * (np.abs(plus_di_s - minus_di_s) / (plus_di_s + minus_di_s).replace(0, np.nan))
    adx_series = dx.ewm(alpha=1 / period, adjust=False).mean()
    adx_val = adx_series.iloc[-1]
    pdi_val = plus_di_s.iloc[-1]
    mdi_val = minus_di_s.iloc[-1]
    adx_rising: bool | None = None
    if len(adx_series) >= 4 and np.isfinite(adx_val) and np.isfinite(adx_series.iloc[-4]):
        adx_rising = bool(float(adx_val) > float(adx_series.iloc[-4]))
    return (
        float(round(adx_val, 4)) if np.isfinite(adx_val) else None,
        float(round(pdi_val, 4)) if np.isfinite(pdi_val) else None,
        float(round(mdi_val, 4)) if np.isfinite(mdi_val) else None,
        adx_rising,
    )


def compute_adx_with_di(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    period: int = 14,
) -> tuple[float | None, float | None, float | None]:
    """Compute Wilder ADX(14), +DI(14), and -DI(14)."""
    adx_val, pdi_val, mdi_val, _ = compute_adx_bundle(highs, lows, closes, period=period)
    return adx_val, pdi_val, mdi_val


def compute_adx(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, period: int = 14) -> float | None:
    adx_val, _, _ = compute_adx_with_di(highs, lows, closes, period=period)
    return adx_val


def compute_supertrend_series(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    period: int = 10,
    multiplier: float = 3.0,
) -> tuple[np.ndarray, list[str]]:
    """Supertrend value/direction per bar (NaN/UNAVAILABLE during warm-up).

    Single implementation: ``compute_supertrend`` (last value) delegates
    here so chart series and signal bundles can never diverge.
    """
    n = len(closes)
    values = np.full(n, np.nan, dtype=float)
    directions = ["UNAVAILABLE"] * n
    if n < period + 2:
        return values, directions
    atr = compute_atr_wilder(highs, lows, closes, period=period)
    hl2 = (highs + lows) / 2.0

    final_upper = np.zeros(n, dtype=float)
    final_lower = np.zeros(n, dtype=float)
    trend_up = np.ones(n, dtype=bool)

    for i in range(period - 1, n):
        a = atr[i] if np.isfinite(atr[i]) else 0.0
        basic_upper = hl2[i] + multiplier * a
        basic_lower = hl2[i] - multiplier * a
        if i == period - 1:
            final_upper[i] = basic_upper
            final_lower[i] = basic_lower
            trend_up[i] = closes[i] >= hl2[i]
            continue

        final_upper[i] = (
            basic_upper
            if (basic_upper < final_upper[i - 1] or closes[i - 1] > final_upper[i - 1])
            else final_upper[i - 1]
        )
        final_lower[i] = (
            basic_lower
            if (basic_lower > final_lower[i - 1] or closes[i - 1] < final_lower[i - 1])
            else final_lower[i - 1]
        )
        if trend_up[i - 1]:
            trend_up[i] = closes[i] >= final_lower[i]
        else:
            trend_up[i] = closes[i] > final_upper[i]

    for i in range(period - 1, n):
        values[i] = final_lower[i] if trend_up[i] else final_upper[i]
        directions[i] = "BULLISH" if trend_up[i] else "BEARISH"
    return values, directions


def compute_supertrend(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    period: int = 10,
    multiplier: float = 3.0,
) -> tuple[Decimal | None, str]:
    """Compute Supertrend (ATR-based trend trailing stop) value and direction."""
    values, directions = compute_supertrend_series(highs, lows, closes, period=period, multiplier=multiplier)
    if len(values) == 0 or not np.isfinite(values[-1]):
        return None, "UNAVAILABLE"
    return _to_dec(float(values[-1]), "0.01"), directions[-1]


def compute_vwap_bands_series(
    bars: list[BrokerCandle],
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    volumes: np.ndarray,
) -> dict[str, np.ndarray]:
    """Session-anchored VWAP ±1σ/±2σ per bar (resets per IST date).

    Extracted from ``calculate_indicators`` unchanged: volume-weighted
    typical price with volume-weighted variance bands.  Zero-volume
    sessions fall back to close (index spot bars before the futures-volume
    proxy is attached), matching the bundle behaviour.
    """
    n = len(bars)
    typical = (highs + lows + closes) / 3.0
    vwap = np.full(n, np.nan, dtype=float)
    upper1 = np.full(n, np.nan, dtype=float)
    lower1 = np.full(n, np.nan, dtype=float)
    upper2 = np.full(n, np.nan, dtype=float)
    lower2 = np.full(n, np.nan, dtype=float)
    cum_pv = 0.0
    cum_v = 0.0
    cum_pv2 = 0.0
    last_ist_date = None
    for idx, bar in enumerate(bars):
        ist_date = to_ist(bar.candle_ts_utc).date()
        if ist_date != last_ist_date:
            cum_pv = 0.0
            cum_v = 0.0
            cum_pv2 = 0.0
            last_ist_date = ist_date
        cum_pv += typical[idx] * volumes[idx]
        cum_pv2 += (typical[idx] ** 2) * volumes[idx]
        cum_v += volumes[idx]
        vwap[idx] = (cum_pv / cum_v) if cum_v > 0 else closes[idx]
        if cum_v > 0:
            var = max(0.0, (cum_pv2 / cum_v) - (vwap[idx] ** 2))
            sd = math.sqrt(var)
            upper1[idx] = vwap[idx] + sd
            lower1[idx] = vwap[idx] - sd
            upper2[idx] = vwap[idx] + 2.0 * sd
            lower2[idx] = vwap[idx] - 2.0 * sd
        else:
            upper1[idx] = lower1[idx] = upper2[idx] = lower2[idx] = vwap[idx]
    return {"vwap": vwap, "upper1": upper1, "lower1": lower1, "upper2": upper2, "lower2": lower2}


def compute_cpr_and_pivots(bars: list[BrokerCandle]) -> dict[str, str]:
    """Compute Central Pivot Range (PP, BC, TC) & R1/S1 strictly from prior IST session."""
    if not bars:
        return {}
    latest_date = to_ist(bars[-1].candle_ts_utc).date()
    prior_bars = [b for b in bars if to_ist(b.candle_ts_utc).date() < latest_date]
    if not prior_bars:
        return {}
    prev_day = to_ist(prior_bars[-1].candle_ts_utc).date()
    ref = [b for b in prior_bars if to_ist(b.candle_ts_utc).date() == prev_day]
    high_v = max(float(b.high_price) for b in ref)
    low_v = min(float(b.low_price) for b in ref)
    close_v = float(ref[-1].close_price)
    pp = (high_v + low_v + close_v) / 3.0
    bc_raw = (high_v + low_v) / 2.0
    tc_raw = (pp - bc_raw) + pp
    bc = min(bc_raw, tc_raw)
    tc = max(bc_raw, tc_raw)
    r1 = 2.0 * pp - low_v
    s1 = 2.0 * pp - high_v
    width_pct = ((tc - bc) / pp * 100.0) if pp > 0 else 0.0
    return {
        "pp": f"{pp:.2f}",
        "bc": f"{bc:.2f}",
        "tc": f"{tc:.2f}",
        "r1": f"{r1:.2f}",
        "s1": f"{s1:.2f}",
        "pdh": f"{high_v:.2f}",
        "pdl": f"{low_v:.2f}",
        "pdc": f"{close_v:.2f}",
        "cpr_width_pct": f"{width_pct:.4f}",
    }


def compute_orb_levels(bars: list[BrokerCandle], orb_minutes: int = 15) -> dict[str, str]:
    """Compute Opening Range Breakout (ORB) high/low for the latest IST trading session."""
    if not bars:
        return {"status": "UNAVAILABLE"}
    latest_date = to_ist(bars[-1].candle_ts_utc).date()
    session_open = datetime.combine(latest_date, time(9, 15), tzinfo=IST)
    orb_cutoff = session_open + timedelta(minutes=orb_minutes)
    orb_bars = [
        b
        for b in bars
        if to_ist(b.candle_ts_utc).date() == latest_date and session_open <= to_ist(b.candle_ts_utc) < orb_cutoff
    ]
    if not orb_bars:
        return {"status": "UNAVAILABLE"}
    orb_h = max(float(b.high_price) for b in orb_bars)
    orb_l = min(float(b.low_price) for b in orb_bars)
    latest_close = float(bars[-1].close_price)
    if latest_close > orb_h:
        sig = "ORB_BULLISH"
    elif latest_close < orb_l:
        sig = "ORB_BEARISH"
    else:
        sig = "INSIDE_ORB"
    return {
        "status": sig,
        "orb_high": f"{orb_h:.2f}",
        "orb_low": f"{orb_l:.2f}",
        "window_minutes": str(orb_minutes),
    }


def compute_volume_profile(bars: list[BrokerCandle], bins: int = 24) -> dict[str, Any]:
    """Compute Volume-at-Price POC, VAH, VAL (70% Value Area) across available candles."""
    if not bars:
        return {"poc": None, "vah": None, "val": None, "price_position": "UNAVAILABLE"}
    lows = [float(b.low_price) for b in bars]
    highs = [float(b.high_price) for b in bars]
    min_p = min(lows)
    max_p = max(highs)
    if max_p <= min_p:
        p = f"{min_p:.2f}"
        return {"poc": p, "vah": p, "val": p, "price_position": "INSIDE_VA"}

    bucket_count = max(8, min(bins, 48))
    step = (max_p - min_p) / bucket_count
    vol_bins = np.zeros(bucket_count, dtype=float)
    for b in bars:
        typical = (float(b.high_price) + float(b.low_price) + float(b.close_price)) / 3.0
        idx = min(bucket_count - 1, max(0, int((typical - min_p) / step)))
        vol_bins[idx] += max(1.0, float(b.volume))

    poc_idx = int(np.argmax(vol_bins))
    total_vol = float(np.sum(vol_bins))
    target_vol = total_vol * 0.70
    acc_vol = float(vol_bins[poc_idx])
    lo_idx = poc_idx
    hi_idx = poc_idx
    while acc_vol < target_vol and (lo_idx > 0 or hi_idx < bucket_count - 1):
        left_vol = float(vol_bins[lo_idx - 1]) if lo_idx > 0 else -1.0
        right_vol = float(vol_bins[hi_idx + 1]) if hi_idx < bucket_count - 1 else -1.0
        if right_vol >= left_vol and hi_idx < bucket_count - 1:
            hi_idx += 1
            acc_vol += float(vol_bins[hi_idx])
        elif lo_idx > 0:
            lo_idx -= 1
            acc_vol += float(vol_bins[lo_idx])
        else:
            break

    poc = min_p + (poc_idx + 0.5) * step
    val = min_p + lo_idx * step
    vah = min_p + (hi_idx + 1) * step
    latest = float(bars[-1].close_price)
    if latest > vah:
        pos = "ABOVE_VA"
    elif latest < val:
        pos = "BELOW_VA"
    else:
        pos = "INSIDE_VA"

    return {
        "poc": f"{poc:.2f}",
        "vah": f"{vah:.2f}",
        "val": f"{val:.2f}",
        "price_position": pos,
    }


def compute_order_flow_imbalance(bids: list[Any], asks: list[Any]) -> dict[str, Any]:
    """Compute 5-level Order Book Imbalance ratio (-1.0 to +1.0) and pressure label."""
    bid_qty = 0
    ask_qty = 0
    best_bid_wall: str | None = None
    best_ask_wall: str | None = None
    max_bid_lvl = -1
    max_ask_lvl = -1

    for b in bids[:5]:
        qty = int(getattr(b, "quantity", b.get("quantity", 0) if isinstance(b, dict) else 0) or 0)
        px = getattr(b, "price", b.get("price") if isinstance(b, dict) else None)
        bid_qty += qty
        if qty > max_bid_lvl and px is not None:
            max_bid_lvl = qty
            best_bid_wall = str(px)

    for a in asks[:5]:
        qty = int(getattr(a, "quantity", a.get("quantity", 0) if isinstance(a, dict) else 0) or 0)
        px = getattr(a, "price", a.get("price") if isinstance(a, dict) else None)
        ask_qty += qty
        if qty > max_ask_lvl and px is not None:
            max_ask_lvl = qty
            best_ask_wall = str(px)

    total = bid_qty + ask_qty
    ratio = ((bid_qty - ask_qty) / total) if total > 0 else 0.0
    if ratio >= 0.35:
        pressure = "STRONG_BUY"
    elif ratio >= 0.12:
        pressure = "BUY_BIAS"
    elif ratio <= -0.35:
        pressure = "STRONG_SELL"
    elif ratio <= -0.12:
        pressure = "SELL_BIAS"
    else:
        pressure = "NEUTRAL"

    return {
        "bid_qty_total": bid_qty,
        "ask_qty_total": ask_qty,
        "imbalance_ratio": round(ratio, 4),
        "pressure": pressure,
        "bid_wall_price": best_bid_wall,
        "ask_wall_price": best_ask_wall,
    }


def compute_mtf_confluence(bundles_by_tf: dict[str, IndicatorBundle]) -> dict[str, Any]:
    """Compute multi-timeframe alignment score (-100 to +100) across 5m/15m/60m/1D."""
    score = 0
    max_score = 0
    per_tf: dict[str, dict[str, Any]] = {}
    weights = {"5m": 25, "15m": 30, "60m": 25, "1D": 20}

    for tf, b in bundles_by_tf.items():
        w = weights.get(tf, 20)
        if b.latest_close is None or b.ema_20 is None:
            per_tf[tf] = {"bias": "UNAVAILABLE", "score": 0}
            continue
        max_score += w
        tf_pts: float = 0.0
        if b.latest_close > b.ema_20:
            tf_pts += w * 0.4
        elif b.latest_close < b.ema_20:
            tf_pts -= w * 0.4
        if b.supertrend_direction == "BULLISH":
            tf_pts += w * 0.35
        elif b.supertrend_direction == "BEARISH":
            tf_pts -= w * 0.35
        if b.rsi_14 is not None:
            if b.rsi_14 >= Decimal("55"):
                tf_pts += w * 0.25
            elif b.rsi_14 <= Decimal("45"):
                tf_pts -= w * 0.25
        score += round(tf_pts)
        tf_bias = "BULLISH" if tf_pts > w * 0.2 else ("BEARISH" if tf_pts < -w * 0.2 else "NEUTRAL")
        per_tf[tf] = {
            "bias": tf_bias,
            "score": round(tf_pts),
            "rsi_14": str(b.rsi_14) if b.rsi_14 is not None else None,
            "supertrend": b.supertrend_direction,
            "above_ema20": bool(b.latest_close > b.ema_20),
        }

    norm_score = round((score / max_score) * 100) if max_score > 0 else 0
    overall = "BULLISH" if norm_score >= 25 else ("BEARISH" if norm_score <= -25 else "MIXED")
    return {"alignment_score": norm_score, "bias": overall, "timeframes": per_tf}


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
    supertrend: Decimal | None = None
    supertrend_direction: str = "UNAVAILABLE"
    vwap_upper_1sd: Decimal | None = None
    vwap_lower_1sd: Decimal | None = None
    cpr: dict[str, str] = field(default_factory=dict)
    orb: dict[str, str] = field(default_factory=dict)
    volume_profile: dict[str, Any] = field(default_factory=dict)
    plus_di_14: Decimal | None = None
    minus_di_14: Decimal | None = None
    bb_width_pct: Decimal | None = None
    adx_rising: bool | None = None
    vwap_cross_count_12: int = 0
    choppiness_index: Decimal | None = None
    candle_body_ratio: Decimal | None = None
    signal_bars_mode: str = "ALL_BARS"
    forming_bar_excluded: bool = False
    forming_bar: dict[str, Any] | None = None


def compute_choppiness_index(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    period: int = 14,
) -> float | None:
    """Compute 14-bar Choppiness Index (0..100; > 61.8 indicates rangebound chop)."""
    n = len(closes)
    if n < period + 1 or period <= 1:
        return None
    prev_close = closes[-period - 1 : -1]
    hi_win = highs[-period:]
    lo_win = lows[-period:]
    tr = np.maximum(
        hi_win - lo_win,
        np.maximum(np.abs(hi_win - prev_close), np.abs(lo_win - prev_close)),
    )
    atr_sum = float(np.sum(tr))
    highest_hi = float(np.max(hi_win))
    lowest_lo = float(np.min(lo_win))
    hl_range = highest_hi - lowest_lo
    if hl_range <= 0.0 or atr_sum <= 0.0:
        return None
    raw_ci = 100.0 * math.log10(atr_sum / hl_range) / math.log10(float(period))
    return round(max(0.0, min(100.0, raw_ci)), 2)


def compute_vwap_cross_count(closes: np.ndarray, vwap_arr: np.ndarray, lookback: int = 12) -> int:
    """Count meaningful VWAP crossovers over the trailing lookback window to detect whipsaw chop."""
    n = min(len(closes), len(vwap_arr), max(2, lookback))
    if n < 2:
        return 0
    c_slice = closes[-n:]
    v_slice = vwap_arr[-n:]
    prev_side = 0
    crosses = 0
    for c, v in zip(c_slice, v_slice, strict=True):
        if not (np.isfinite(c) and np.isfinite(v)) or v <= 0.0:
            continue
        rel = (float(c) - float(v)) / float(v)
        if abs(rel) < 0.0002:
            continue
        side = 1 if rel > 0 else -1
        if prev_side != 0 and side != prev_side:
            crosses += 1
        prev_side = side
    return crosses


def _to_dec(val: float, places: str = "0.0001") -> Decimal | None:
    if not np.isfinite(val):
        return None
    return Decimal(str(val)).quantize(Decimal(places))


def calculate_indicators(
    candles: list[BrokerCandle],
    timeframe: str = "5m",
    *,
    closed_bars_only: bool = False,
    now_utc: datetime | None = None,
) -> IndicatorBundle:
    """Compute full technical indicator suite from ordered candles (closed bars when closed_bars_only=True)."""
    ordered_bars = sorted(candles, key=lambda c: c.candle_ts_utc)
    closed_bars, forming = split_closed_and_forming_bars(ordered_bars, timeframe=timeframe, now_utc=now_utc)
    forming_payload: dict[str, Any] | None = (
        {
            "candle_ts_utc": forming.candle_ts_utc.isoformat(),
            "open": str(forming.open_price),
            "high": str(forming.high_price),
            "low": str(forming.low_price),
            "close": str(forming.close_price),
            "volume": int(forming.volume or 0),
            "display_only": True,
        }
        if forming is not None
        else None
    )
    forming_excluded = bool(closed_bars_only and forming is not None and len(closed_bars) >= 1)
    bars = closed_bars if forming_excluded else ordered_bars
    signal_mode = "CLOSED_BARS_ONLY" if closed_bars_only else "INCLUDING_FORMING"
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
            signal_bars_mode=signal_mode,
            forming_bar_excluded=forming_excluded,
            forming_bar=forming_payload,
        )

    opens = np.array([float(b.open_price) for b in bars], dtype=float)
    highs = np.array([float(b.high_price) for b in bars], dtype=float)
    lows = np.array([float(b.low_price) for b in bars], dtype=float)
    closes = np.array([float(b.close_price) for b in bars], dtype=float)
    volumes = np.array([float(b.volume) for b in bars], dtype=float)

    ema9_arr = compute_ema_series(closes, 9)
    ema20_arr = compute_ema_series(closes, 20)
    ema50_arr = compute_ema_series(closes, 50)

    # Session-anchored VWAP + standard deviation bands (resets per IST date)
    vwap_bands = compute_vwap_bands_series(bars, highs, lows, closes, volumes)
    vwap_arr = vwap_bands["vwap"]
    # Bundle exposes ±1σ only when the session actually traded volume
    # (zero-volume fallback collapses bands onto VWAP; reporting that as a
    # measured band would be fabrication).
    last_session_vol = float(
        sum(
            volumes[i]
            for i, b in enumerate(bars)
            if to_ist(b.candle_ts_utc).date() == to_ist(bars[-1].candle_ts_utc).date()
        )
    )
    vwap_upper_1sd = _to_dec(float(vwap_bands["upper1"][-1]), "0.01") if last_session_vol > 0 else None
    vwap_lower_1sd = _to_dec(float(vwap_bands["lower1"][-1]), "0.01") if last_session_vol > 0 else None

    supertrend_val, supertrend_dir = compute_supertrend(highs, lows, closes)
    cpr_levels = compute_cpr_and_pivots(bars)
    orb_levels = compute_orb_levels(bars, orb_minutes=15)

    rsi_arr = compute_rsi_wilder(closes, 14)
    atr_arr = compute_atr_wilder(highs, lows, closes, 14)
    adx_val, plus_di_val, minus_di_val, adx_rising = compute_adx_bundle(highs, lows, closes, 14)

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
    bb_width_pct = (
        _to_dec(((float(bb_upper[-1]) - float(bb_lower[-1])) / float(bb_mid[-1])) * 100.0, "0.0001")
        if np.isfinite(bb_mid[-1]) and float(bb_mid[-1]) > 0 and np.isfinite(bb_upper[-1]) and np.isfinite(bb_lower[-1])
        else None
    )

    vol_sma = float(np.mean(volumes[-20:])) if len(volumes) >= 5 else float(np.mean(volumes))
    vol_ratio = (volumes[-1] / vol_sma) if vol_sma > 0 else 1.0
    chop_idx = compute_choppiness_index(highs, lows, closes, period=14)
    vwap_crosses = compute_vwap_cross_count(closes, vwap_arr, lookback=12)
    latest_range = float(highs[-1] - lows[-1])
    body_ratio = (
        abs(float(closes[-1] - opens[-1])) / latest_range if latest_range > 0.0 else 0.0
    )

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
        supertrend=supertrend_val,
        supertrend_direction=supertrend_dir,
        vwap_upper_1sd=vwap_upper_1sd,
        vwap_lower_1sd=vwap_lower_1sd,
        cpr=cpr_levels,
        orb=orb_levels,
        volume_profile=compute_volume_profile(bars),
        plus_di_14=Decimal(str(plus_di_val)).quantize(Decimal("0.01")) if plus_di_val is not None else None,
        minus_di_14=Decimal(str(minus_di_val)).quantize(Decimal("0.01")) if minus_di_val is not None else None,
        bb_width_pct=bb_width_pct,
        adx_rising=adx_rising,
        vwap_cross_count_12=vwap_crosses,
        choppiness_index=_to_dec(chop_idx, "0.01") if chop_idx is not None else None,
        candle_body_ratio=_to_dec(body_ratio, "0.001"),
        signal_bars_mode=signal_mode,
        forming_bar_excluded=forming_excluded,
        forming_bar=forming_payload,
    )
