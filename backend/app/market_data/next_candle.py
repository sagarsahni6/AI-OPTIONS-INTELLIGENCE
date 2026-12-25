"""Next Candle Prediction (Phase 3 v1 + Phase 4 ML) — research telemetry only.

Honesty contract (plan §3): direction at 5m/15m is close to a coin flip;
the forecast is P(up/flat/down) + range/close intervals with a visible
track record, never a confident single candle.  Predictions are stored
immutably before/without lookahead (features use only bars ≤ T), scored
once at T+1 close, and refused — with the reason recorded — when candle
inputs are stale or too thin.

GUARDRAIL: this module must never feed execution/EV/risk/sizing.  It
imports nothing from those packages; a unit test asserts that.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import numpy as np
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerAdapter, BrokerCandle
from app.core.exceptions import ValidationError
from app.core.logging import get_logger
from app.core.market_session import is_nse_trading_day
from app.core.time_utils import IST, to_ist, to_utc, utc_now
from app.indicators.engine import (
    TIMEFRAME_MINUTES,
    compute_atr_wilder,
    compute_rsi_wilder,
    compute_vwap_bands_series,
    split_closed_and_forming_bars,
)
from app.models.chart import NextCandleCalibrationState, NextCandlePrediction

logger = get_logger(__name__)

SUPPORTED_SYMBOLS = ("NIFTY", "BANKNIFTY")
SUPPORTED_TIMEFRAMES = ("5m", "15m")
MODEL_VERSION_V1 = "v1-rules-1"
FLAT_ATR_FRACTION = 0.25
CALIBRATED_MIN_SCORED = 500
MIN_HISTORY_BARS = 60
MIN_ML_SAMPLES = 1500
_SESSION_OPEN = time(9, 15)
_SESSION_LAST_BAR_END = time(15, 30)
_PRIOR_BASE_RATES = {"up": 0.40, "flat": 0.20, "down": 0.40}
_FEATURE_KEYS = (
    "ret_1_atr",
    "ret_3_atr",
    "ret_6_atr",
    "body_ratio",
    "upper_wick_ratio",
    "lower_wick_ratio",
    "range_expansion",
    "vwap_dist_atr",
    "rsi_14",
    "volume_ratio_tod",
    "atr_pct",
    "realised_vol_pct",
    "minutes_since_open",
    "is_expiry_day",
    "vix_level",
    "vix_change_pct",
    "gex_sign",
    "pcr_oi",
    "pcr_shift",
    "oi_change_pct",
    "dist_call_wall_pct",
    "dist_put_wall_pct",
    "dist_max_pain_pct",
    "regime_trend_strength",
)


def validate_symbol_timeframe(symbol: str, timeframe: str) -> tuple[str, str]:
    sym = symbol.strip().upper()
    tf = timeframe.strip()
    if tf == "1m":
        raise ValidationError(
            "Next-candle prediction is not offered on 1m: microstructure noise "
            "(bid/ask bounce) dominates and would manufacture false precision. Use 5m or 15m.",
            code="NEXT_CANDLE_1M_REFUSED",
        )
    if tf not in SUPPORTED_TIMEFRAMES:
        raise ValidationError(
            f"Next-candle prediction supports {SUPPORTED_TIMEFRAMES}, got '{timeframe}'",
            code="NEXT_CANDLE_TIMEFRAME_UNSUPPORTED",
        )
    if sym not in SUPPORTED_SYMBOLS:
        raise ValidationError(
            f"Next-candle prediction supports {SUPPORTED_SYMBOLS}, got '{symbol}'",
            code="NEXT_CANDLE_SYMBOL_UNSUPPORTED",
        )
    return sym, tf


def next_trading_day(day: date) -> date:
    candidate = day + timedelta(days=1)
    while not is_nse_trading_day(candidate):
        candidate += timedelta(days=1)
    return candidate


def target_start_after(as_of_start_utc: datetime, timeframe: str) -> datetime:
    """Start (UTC) of the candle after the one starting at ``as_of_start_utc``."""
    step = TIMEFRAME_MINUTES[timeframe]
    as_of_ist = to_ist(as_of_start_utc)
    nxt = as_of_ist + timedelta(minutes=step)
    if nxt.date() != as_of_ist.date() or nxt.time() >= _SESSION_LAST_BAR_END:
        nxt_day = next_trading_day(as_of_ist.date())
        nxt = datetime.combine(nxt_day, _SESSION_OPEN, tzinfo=IST)
    return nxt.astimezone(UTC)


def outcome_class(open_price: float, close_price: float, atr_pts: float) -> str:
    body = close_price - open_price
    if abs(body) < FLAT_ATR_FRACTION * atr_pts:
        return "flat"
    return "up" if body > 0 else "down"


def brier_multiclass(p_up: float, p_flat: float, p_down: float, outcome: str) -> float:
    targets = {"up": (1.0, 0.0, 0.0), "flat": (0.0, 1.0, 0.0), "down": (0.0, 0.0, 1.0)}[outcome]
    return sum((p - t) ** 2 for p, t in zip((p_up, p_flat, p_down), targets, strict=True))


# ---------------------------------------------------------------- features
def extract_features(
    closed_candles: list[BrokerCandle],
    timeframe: str,
    context: dict[str, Any] | None = None,
) -> dict[str, float | None]:
    """Features as of the last closed candle T.  Uses only bars ≤ T."""
    ctx = context or {}
    bars = sorted(closed_candles, key=lambda c: c.candle_ts_utc)
    if len(bars) < 20:
        raise ValidationError("Insufficient closed candles for features", code="INSUFFICIENT_HISTORY")
    opens = np.array([float(b.open_price) for b in bars])
    highs = np.array([float(b.high_price) for b in bars])
    lows = np.array([float(b.low_price) for b in bars])
    closes = np.array([float(b.close_price) for b in bars])
    volumes = np.array([float(b.volume) for b in bars])
    atr_arr = compute_atr_wilder(highs, lows, closes, 14)
    atr = (
        float(atr_arr[-1]) if np.isfinite(atr_arr[-1]) and atr_arr[-1] > 0 else float(np.mean(highs[-14:] - lows[-14:]))
    )
    atr = max(atr, 1e-6)
    rsi_arr = compute_rsi_wilder(closes, 14)
    vwap = compute_vwap_bands_series(bars, highs, lows, closes, volumes)["vwap"]
    last = bars[-1]
    rng = max(float(highs[-1] - lows[-1]), 1e-6)
    body = float(closes[-1] - opens[-1])

    def _ret(n: int) -> float:
        return float((closes[-1] - closes[-1 - n]) / atr) if len(closes) > n else 0.0

    # Volume vs same time-of-day average over prior sessions in window.
    last_ist = to_ist(last.candle_ts_utc)
    tod_vols = [
        float(b.volume) for b in bars[:-1] if to_ist(b.candle_ts_utc).time() == last_ist.time() and float(b.volume) > 0
    ]
    if tod_vols and volumes[-1] > 0:
        volume_ratio: float | None = float(volumes[-1] / np.mean(tod_vols))
    elif volumes[-1] > 0 and np.mean(volumes[-20:]) > 0:
        volume_ratio = float(volumes[-1] / np.mean(volumes[-20:]))
    else:
        volume_ratio = None

    log_rets = np.diff(np.log(np.maximum(closes[-21:], 1e-9)))
    realised_vol = float(np.std(log_rets) * 100.0) if len(log_rets) >= 5 else None
    minutes_since_open = (last_ist.hour * 60 + last_ist.minute) - (9 * 60 + 15)
    recent_ranges = highs[-6:-1] - lows[-6:-1]

    def _ctx_float(key: str) -> float | None:
        val = ctx.get(key)
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    return {
        "ret_1_atr": round(_ret(1), 4),
        "ret_3_atr": round(_ret(3), 4),
        "ret_6_atr": round(_ret(6), 4),
        "body_ratio": round(body / rng, 4),
        "upper_wick_ratio": round(float(highs[-1] - max(opens[-1], closes[-1])) / rng, 4),
        "lower_wick_ratio": round(float(min(opens[-1], closes[-1]) - lows[-1]) / rng, 4),
        "range_expansion": round(rng / float(np.mean(recent_ranges)), 4) if len(recent_ranges) else 1.0,
        "vwap_dist_atr": round(float((closes[-1] - vwap[-1]) / atr), 4) if np.isfinite(vwap[-1]) else None,
        "rsi_14": round(float(rsi_arr[-1]), 2) if np.isfinite(rsi_arr[-1]) else None,
        "volume_ratio_tod": round(volume_ratio, 4) if volume_ratio is not None else None,
        "atr_pct": round(atr / float(closes[-1]) * 100.0, 4),
        "realised_vol_pct": round(realised_vol, 4) if realised_vol is not None else None,
        "minutes_since_open": float(minutes_since_open),
        "is_expiry_day": 1.0 if ctx.get("is_expiry_day") else 0.0,
        "vix_level": _ctx_float("vix_level"),
        "vix_change_pct": _ctx_float("vix_change_pct"),
        "gex_sign": _ctx_float("gex_sign"),
        "pcr_oi": _ctx_float("pcr_oi"),
        "pcr_shift": _ctx_float("pcr_shift"),
        "oi_change_pct": _ctx_float("oi_change_pct"),
        "dist_call_wall_pct": _ctx_float("dist_call_wall_pct"),
        "dist_put_wall_pct": _ctx_float("dist_put_wall_pct"),
        "dist_max_pain_pct": _ctx_float("dist_max_pain_pct"),
        "regime_trend_strength": _ctx_float("regime_trend_strength"),
        "_atr_pts": round(atr, 4),
        "_reference_close": float(closes[-1]),
    }


def _empirical_stats(bars: list[BrokerCandle]) -> dict[str, Any]:
    """Conditioned base rates + interval factors from history (outcomes known).

    For each historical bar i (ATR known), the *next* bar is the outcome —
    the same T→T+1 alignment the live model predicts, no lookahead into
    the final bar (its outcome is unknown and excluded).
    """
    highs = np.array([float(b.high_price) for b in bars])
    lows = np.array([float(b.low_price) for b in bars])
    closes = np.array([float(b.close_price) for b in bars])
    opens = np.array([float(b.open_price) for b in bars])
    atr_arr = compute_atr_wilder(highs, lows, closes, 14)
    counts = {"up": 0, "flat": 0, "down": 0}
    range_ratios: list[float] = []
    containment: list[float] = []
    close_ratios: list[float] = []
    flat_by_expansion: dict[str, list[int]] = {"expanded": [], "contracted": []}
    for i in range(14, len(bars) - 1):
        atr = float(atr_arr[i])
        if not math.isfinite(atr) or atr <= 0:
            continue
        # Skip overnight gaps: outcome must be the next bar same session.
        if to_ist(bars[i + 1].candle_ts_utc).date() != to_ist(bars[i].candle_ts_utc).date():
            continue
        cls = outcome_class(float(opens[i + 1]), float(closes[i + 1]), atr)
        counts[cls] += 1
        range_ratios.append(float(highs[i + 1] - lows[i + 1]) / atr)
        ref = float(closes[i])
        containment.append(max(abs(float(highs[i + 1]) - ref), abs(float(lows[i + 1]) - ref)) / atr)
        close_ratios.append(abs(float(closes[i + 1] - opens[i + 1])) / atr)
        expansion = float(highs[i] - lows[i]) / atr
        bucket = "expanded" if expansion >= 1.2 else "contracted"
        flat_by_expansion[bucket].append(1 if cls == "flat" else 0)
    n = sum(counts.values())
    if n >= 100:
        # Laplace-smoothed empirical base rates.
        base = {k: (counts[k] + 2.0) / (n + 6.0) for k in counts}
        stats: dict[str, Any] = {
            "base_rates": base,
            "base_rate_samples": n,
            "expected_range_factor": float(np.median(range_ratios)) if range_ratios else 1.0,
            "range_half_width_factor": float(np.quantile(containment, 0.70)) if containment else 0.85,
            "close_half_width_factor": float(np.quantile(close_ratios, 0.70)) if close_ratios else 0.60,
            "flat_rate_expanded": (
                float(np.mean(flat_by_expansion["expanded"])) if len(flat_by_expansion["expanded"]) >= 30 else None
            ),
            "flat_rate_contracted": (
                float(np.mean(flat_by_expansion["contracted"])) if len(flat_by_expansion["contracted"]) >= 30 else None
            ),
        }
    else:
        stats = {
            "base_rates": dict(_PRIOR_BASE_RATES),
            "base_rate_samples": n,
            "expected_range_factor": 1.0,
            "range_half_width_factor": 0.85,
            "close_half_width_factor": 0.60,
            "flat_rate_expanded": None,
            "flat_rate_contracted": None,
        }
    return stats


def _clip(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def predict_v1(
    closed_candles: list[BrokerCandle],
    timeframe: str,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Rule/statistical forecast.  Pure function of bars ≤ T + context."""
    bars = sorted(closed_candles, key=lambda c: c.candle_ts_utc)
    feats = extract_features(bars, timeframe, context)
    stats = _empirical_stats(bars)
    base = stats["base_rates"]
    atr = float(feats["_atr_pts"])
    ref_close = float(feats["_reference_close"])

    contributions: list[tuple[str, float]] = []

    def _add(label: str, value: float) -> None:
        if value:
            contributions.append((label, value))

    # Momentum persistence is weak at this horizon — small weights, hard caps.
    _add("3-bar momentum", 0.10 * _clip(float(feats["ret_3_atr"] or 0.0), -2.0, 2.0))
    _add("last candle body", 0.08 * _clip(float(feats["body_ratio"] or 0.0), -1.0, 1.0))
    # VWAP distance: mean-reversion prior under positive gamma, trend prior
    # under negative gamma; mild mean reversion when GEX unknown.
    vwap_dist = feats["vwap_dist_atr"]
    if vwap_dist is not None:
        gex_sign = feats["gex_sign"]
        coef = (
            -0.14
            if (gex_sign is not None and gex_sign > 0)
            else (0.10 if (gex_sign is not None and gex_sign < 0) else -0.06)
        )
        label = (
            "above VWAP with positive gamma (mean-reversion prior)"
            if coef < 0 and vwap_dist > 0
            else "below VWAP with positive gamma (mean-reversion prior)"
            if coef < 0
            else "VWAP distance with negative gamma (trend prior)"
        )
        _add(label, coef * _clip(float(vwap_dist), -2.5, 2.5))
    rsi = feats["rsi_14"]
    if rsi is not None:
        if rsi >= 70:
            _add(f"RSI {rsi:.0f} overbought", -0.12)
        elif rsi <= 30:
            _add(f"RSI {rsi:.0f} oversold", 0.12)
    pcr_shift = feats["pcr_shift"]
    if pcr_shift is not None:
        _add("PCR shift", 0.08 * _clip(float(pcr_shift), -1.0, 1.0))
    oi_change = feats["oi_change_pct"]
    if oi_change is not None and feats["ret_1_atr"]:
        _add(
            "OI change confirming last move",
            0.05 * _clip(float(oi_change), -2.0, 2.0) * (1.0 if float(feats["ret_1_atr"]) > 0 else -1.0),
        )
    # Walls/max-pain magnet on expiry day.
    if feats["is_expiry_day"]:
        dist_mp = feats["dist_max_pain_pct"]
        if dist_mp is not None and abs(float(dist_mp)) > 0.05:
            _add("expiry max-pain magnet", -0.10 * _clip(float(dist_mp), -1.0, 1.0))
    minutes = float(feats["minutes_since_open"] or 0.0)
    tod_range_factor = 1.25 if minutes < 30 else (0.85 if 120 <= minutes <= 270 else (1.15 if minutes >= 330 else 1.0))

    score = _clip(sum(v for _, v in contributions), -0.85, 0.85)

    # Flat probability: conditioned empirical rate when available.
    expansion = float(feats["range_expansion"] or 1.0)
    if expansion >= 1.2 and stats["flat_rate_expanded"] is not None:
        p_flat = float(stats["flat_rate_expanded"])
    elif expansion < 1.2 and stats["flat_rate_contracted"] is not None:
        p_flat = float(stats["flat_rate_contracted"])
    else:
        p_flat = float(base["flat"])
    if 120 <= minutes <= 270:  # midday chop
        p_flat = min(0.45, p_flat * 1.15)
    p_flat = _clip(p_flat, 0.05, 0.50)

    directional = 1.0 - p_flat
    base_up_share = float(base["up"]) / max(float(base["up"]) + float(base["down"]), 1e-9)
    up_share = _clip(1.0 / (1.0 + math.exp(-(math.log(base_up_share / (1 - base_up_share)) + score))), 0.20, 0.80)
    p_up = directional * up_share
    p_down = directional * (1.0 - up_share)

    expected_range = atr * float(stats["expected_range_factor"]) * tod_range_factor
    range_half = atr * float(stats["range_half_width_factor"]) * tod_range_factor
    close_half = atr * float(stats["close_half_width_factor"]) * tod_range_factor
    drift = (p_up - p_down) * 0.25 * atr  # small directional centre shift
    centre = ref_close + drift

    drivers = [
        f"{label}: {'supports up' if value > 0 else 'supports down'}"
        for label, value in sorted(contributions, key=lambda kv: abs(kv[1]), reverse=True)[:4]
    ]
    if not drivers:
        drivers = ["No strong directional feature — probabilities stay near base rates (honest near-coin-flip)"]
    drivers.append(
        f"Range from ATR {atr:.1f} pts × time-of-day factor {tod_range_factor:.2f}; "
        f"base rates from {stats['base_rate_samples']} historical bars"
        if stats["base_rate_samples"] >= 100
        else f"Range from ATR {atr:.1f} pts; history too thin for empirical base rates, prior used"
    )

    return {
        "p_up": round(p_up, 4),
        "p_flat": round(p_flat, 4),
        "p_down": round(1.0 - round(p_up, 4) - round(p_flat, 4), 4),
        "range_band": [round(centre - range_half, 2), round(centre + range_half, 2)],
        "close_band": [round(centre - close_half, 2), round(centre + close_half, 2)],
        "expected_range_pts": round(expected_range, 2),
        "atr_pts": round(atr, 2),
        "reference_close": ref_close,
        "drivers": drivers,
        "features": {k: v for k, v in feats.items() if not k.startswith("_")},
        "base_rates": {k: round(float(v), 4) for k, v in base.items()},
        "base_rate_samples": stats["base_rate_samples"],
        "model_version": MODEL_VERSION_V1,
    }


# ------------------------------------------------------------------ storage
def prediction_payload(row: NextCandlePrediction) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "symbol": row.symbol,
        "timeframe": row.timeframe,
        "status": row.status,
        "refusal_reason": row.refusal_reason,
        "target_start": to_utc(row.target_candle_start).isoformat(),
        "as_of_candle_start": to_utc(row.as_of_candle_start).isoformat() if row.as_of_candle_start else None,
        "p_up": row.p_up,
        "p_flat": row.p_flat,
        "p_down": row.p_down,
        "range_band": [float(row.range_lo), float(row.range_hi)] if row.range_lo is not None else None,
        "close_band": [float(row.close_lo), float(row.close_hi)] if row.close_lo is not None else None,
        "expected_range_pts": float(row.expected_range_pts) if row.expected_range_pts is not None else None,
        "atr_pts": float(row.atr_pts) if row.atr_pts is not None else None,
        "drivers": row.drivers or [],
        "calibrated": bool(row.calibrated),
        "model_version": row.model_version,
        "provenance": row.provenance,
        "created_at": to_utc(row.created_at).isoformat() if row.created_at else None,
        "outcome_class": row.outcome_class,
        "outcome": (
            {
                "open": float(row.outcome_open) if row.outcome_open is not None else None,
                "high": float(row.outcome_high) if row.outcome_high is not None else None,
                "low": float(row.outcome_low) if row.outcome_low is not None else None,
                "close": float(row.outcome_close) if row.outcome_close is not None else None,
            }
            if row.status == "SCORED"
            else None
        ),
        "brier": float(row.brier) if row.brier is not None else None,
        "interval_covered": row.interval_covered,
        "close_covered": row.close_covered,
        "scored_at": to_utc(row.scored_at).isoformat() if row.scored_at else None,
    }


async def track_record(db: AsyncSession, symbol: str, timeframe: str) -> dict[str, Any]:
    rows = (
        await db.scalars(
            select(NextCandlePrediction).where(
                NextCandlePrediction.symbol == symbol,
                NextCandlePrediction.timeframe == timeframe,
                NextCandlePrediction.status == "SCORED",
            )
        )
    ).all()
    n = len(rows)
    if n == 0:
        return {
            "scored_count": 0,
            "brier": None,
            "base_rate_brier": None,
            "interval_coverage_70": None,
            "close_coverage_70": None,
            "hit_rate": None,
            "calibrated": False,
            "calibrated_min_scored": CALIBRATED_MIN_SCORED,
        }
    hits = 0
    for r in rows:
        probs = {"up": r.p_up or 0.0, "flat": r.p_flat or 0.0, "down": r.p_down or 0.0}
        if max(probs, key=lambda k: probs[k]) == r.outcome_class:
            hits += 1
    return {
        "scored_count": n,
        "brier": round(float(np.mean([float(r.brier) for r in rows if r.brier is not None])), 4),
        "base_rate_brier": round(
            float(np.mean([float(r.base_rate_brier) for r in rows if r.base_rate_brier is not None])), 4
        )
        if any(r.base_rate_brier is not None for r in rows)
        else None,
        "interval_coverage_70": round(float(np.mean([1.0 if r.interval_covered else 0.0 for r in rows])), 4),
        "close_coverage_70": round(float(np.mean([1.0 if r.close_covered else 0.0 for r in rows])), 4),
        "hit_rate": round(hits / n, 4),
        "calibrated": n >= CALIBRATED_MIN_SCORED,
        "calibrated_min_scored": CALIBRATED_MIN_SCORED,
    }


def _stale_reason(closed: list[BrokerCandle], timeframe: str, now: datetime) -> str | None:
    if len(closed) < MIN_HISTORY_BARS:
        return f"INSUFFICIENT_HISTORY: {len(closed)} closed bars (<{MIN_HISTORY_BARS})"
    last = closed[-1]
    step = TIMEFRAME_MINUTES[timeframe]
    last_end = to_utc(last.candle_ts_utc) + timedelta(minutes=step)
    now_ist = to_ist(now)
    market_open_now = is_nse_trading_day(now_ist.date()) and _SESSION_OPEN <= now_ist.time() < _SESSION_LAST_BAR_END
    if market_open_now:
        max_age = timedelta(minutes=max(2 * step, 10))
        if now - last_end > max_age:
            age_min = (now - last_end).total_seconds() / 60
            return f"STALE_CANDLES: last closed bar ended {last_end.isoformat()}, {age_min:.0f}m ago"
    else:
        if now - last_end > timedelta(days=5):
            return f"STALE_CANDLES: last closed bar ended {last_end.isoformat()} (>5 days ago)"
    return None


async def _gather_context(db: AsyncSession, broker: BrokerAdapter, symbol: str, spot: float) -> dict[str, Any]:
    """Optional chain/VIX context; every field honestly None when absent."""
    ctx: dict[str, Any] = {}
    try:
        from app.analytics.service import AnalyticsService

        chain = await AnalyticsService(broker).get_enriched_option_chain(db, symbol)
        total_gex = chain.get("total_net_gex")
        if total_gex is not None:
            ctx["gex_sign"] = 1.0 if float(total_gex) > 0 else (-1.0 if float(total_gex) < 0 else 0.0)
        if chain.get("pcr_oi") is not None:
            ctx["pcr_oi"] = float(chain["pcr_oi"])
        expiry_raw = chain.get("expiry_date")
        if expiry_raw:
            expiry = date.fromisoformat(str(expiry_raw)[:10])
            ctx["is_expiry_day"] = expiry == to_ist(utc_now()).date()
        if spot > 0:
            if chain.get("oi_resistance_strike"):
                ctx["dist_call_wall_pct"] = (float(chain["oi_resistance_strike"]) - spot) / spot * 100.0
            if chain.get("oi_support_strike"):
                ctx["dist_put_wall_pct"] = (float(chain["oi_support_strike"]) - spot) / spot * 100.0
            if chain.get("max_pain_strike"):
                ctx["dist_max_pain_pct"] = (float(chain["max_pain_strike"]) - spot) / spot * 100.0
        # PCR shift / OI change vs earliest snapshot today, when recorded.
        from app.models.market import OptionChainSnapshot

        today_start = datetime.combine(to_ist(utc_now()).date(), time(9, 0), tzinfo=IST).astimezone(UTC)
        first_snap = await db.scalar(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == symbol,
                OptionChainSnapshot.snapshot_ts >= today_start,
            )
            .order_by(OptionChainSnapshot.snapshot_ts.asc())
            .limit(1)
        )
        if first_snap is not None and first_snap.pcr_oi is not None and ctx.get("pcr_oi") is not None:
            ctx["pcr_shift"] = float(ctx["pcr_oi"]) - float(first_snap.pcr_oi)
    except Exception as exc:  # context is optional; candles are the input
        logger.info("next_candle_context_unavailable", symbol=symbol, error=str(exc))
    try:
        from app.market_data.ingestion.service import MarketDataService

        quote = await MarketDataService(broker).get_quote_for_symbol(db, "INDIA_VIX")
        ctx["vix_level"] = float(quote["ltp"])
        prev = quote.get("prev_close")
        if prev:
            ctx["vix_change_pct"] = (float(quote["ltp"]) - float(prev)) / float(prev) * 100.0
    except Exception:
        pass
    return ctx


async def generate_prediction(
    db: AsyncSession,
    broker: BrokerAdapter,
    symbol: str,
    timeframe: str,
    *,
    now: datetime | None = None,
    candles_override: list[BrokerCandle] | None = None,
    context_override: dict[str, Any] | None = None,
) -> NextCandlePrediction:
    """Create (or return the existing immutable) prediction for T+1.

    A REFUSED row may be superseded before the target opens if fresh data
    arrives — it was never a prediction.  PENDING/SCORED rows are returned
    unchanged forever.
    """
    sym, tf = validate_symbol_timeframe(symbol, timeframe)
    now_utc = to_utc(now or utc_now())
    if candles_override is not None:
        candles = candles_override
        provenance = candles[-1].provenance.value if candles else "UNAVAILABLE"
    else:
        from app.market_data.ingestion.service import MarketDataService

        svc = MarketDataService(broker)
        inst, candles = await svc.get_candles(db, sym, timeframe=tf, limit=500)
        candles = await svc.attach_index_futures_proxy(db, inst, candles, tf)
        provenance = candles[-1].provenance.value if candles else "UNAVAILABLE"
    closed, _forming = split_closed_and_forming_bars(candles, timeframe=tf, now_utc=now_utc)
    if not closed:
        raise ValidationError("No closed candles available", code="INSUFFICIENT_HISTORY")
    # Align to the session candle grid so repeated generation inside the
    # same bar resolves to the same immutable target row even if the
    # broker timestamps bars with small offsets.
    step_min = TIMEFRAME_MINUTES[tf]
    last_ist = to_ist(closed[-1].candle_ts_utc)
    session_open_dt = datetime.combine(last_ist.date(), _SESSION_OPEN, tzinfo=IST)
    elapsed = int((last_ist - session_open_dt).total_seconds() // 60)
    aligned_as_of = (session_open_dt + timedelta(minutes=(elapsed // step_min) * step_min)).astimezone(UTC)
    target = target_start_after(aligned_as_of, tf)

    existing = await db.scalar(
        select(NextCandlePrediction).where(
            NextCandlePrediction.symbol == sym,
            NextCandlePrediction.timeframe == tf,
            NextCandlePrediction.target_candle_start == target,
        )
    )
    if existing is not None and existing.status != "REFUSED":
        return existing

    refusal = _stale_reason(closed, tf, now_utc)
    scored = await track_record(db, sym, tf)
    if refusal is not None:
        if existing is not None:
            return existing
        row = NextCandlePrediction(
            symbol=sym,
            timeframe=tf,
            target_candle_start=target,
            as_of_candle_start=to_utc(closed[-1].candle_ts_utc),
            status="REFUSED",
            refusal_reason=refusal,
            model_version=MODEL_VERSION_V1,
            calibrated=bool(scored["calibrated"]),
            drivers=[f"Prediction unavailable — {refusal}"],
            features={},
            provenance=provenance,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row

    spot = float(closed[-1].close_price)
    context = context_override if context_override is not None else await _gather_context(db, broker, sym, spot)
    forecast = predict_v1(closed, tf, context)
    # Phase 4: active ML model (skill-gated) overrides probabilities only;
    # intervals/drivers stay with the transparent v1 construction.
    ml_probs = await _ml_probabilities(db, sym, tf, forecast["features"])
    if ml_probs is not None:
        forecast = {
            **forecast,
            "p_up": ml_probs[0],
            "p_flat": ml_probs[1],
            "p_down": ml_probs[2],
            "model_version": ml_probs[3],
            "drivers": [*forecast["drivers"], "Probabilities from calibrated LightGBM model (skill-gated)"],
        }

    values: dict[str, Any] = {
        "as_of_candle_start": to_utc(closed[-1].candle_ts_utc),
        "status": "PENDING",
        "refusal_reason": None,
        "model_version": forecast["model_version"],
        "calibrated": bool(scored["calibrated"]),
        "p_up": forecast["p_up"],
        "p_flat": forecast["p_flat"],
        "p_down": forecast["p_down"],
        "range_lo": Decimal(str(forecast["range_band"][0])),
        "range_hi": Decimal(str(forecast["range_band"][1])),
        "close_lo": Decimal(str(forecast["close_band"][0])),
        "close_hi": Decimal(str(forecast["close_band"][1])),
        "expected_range_pts": Decimal(str(forecast["expected_range_pts"])),
        "atr_pts": Decimal(str(forecast["atr_pts"])),
        "reference_close": Decimal(str(forecast["reference_close"])),
        "drivers": forecast["drivers"],
        "features": {
            **forecast["features"],
            "base_rates": forecast["base_rates"],
            "base_rate_samples": forecast["base_rate_samples"],
            "created_before_open": now_utc < target,
            "context_keys_present": sorted(k for k, v in context.items() if v is not None),
        },
        "provenance": provenance,
    }
    if existing is not None:  # supersede a refusal before target opens
        for key, value in values.items():
            setattr(existing, key, value)
        row = existing
    else:
        row = NextCandlePrediction(symbol=sym, timeframe=tf, target_candle_start=target, **values)
        db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


def score_prediction(row: NextCandlePrediction, outcome: BrokerCandle) -> NextCandlePrediction:
    """Score once at target close; already-scored rows are untouched."""
    if row.status == "SCORED":
        return row
    if row.status != "PENDING" or row.p_up is None or row.atr_pts is None:
        return row
    o, h, low, c = (
        float(outcome.open_price),
        float(outcome.high_price),
        float(outcome.low_price),
        float(outcome.close_price),
    )
    cls = outcome_class(o, c, float(row.atr_pts))
    base = (row.features or {}).get("base_rates") or _PRIOR_BASE_RATES
    row.outcome_class = cls
    row.outcome_open = Decimal(str(o))
    row.outcome_high = Decimal(str(h))
    row.outcome_low = Decimal(str(low))
    row.outcome_close = Decimal(str(c))
    row.brier = Decimal(str(round(brier_multiclass(row.p_up, row.p_flat or 0.0, row.p_down or 0.0, cls), 6)))
    row.base_rate_brier = Decimal(
        str(round(brier_multiclass(float(base["up"]), float(base["flat"]), float(base["down"]), cls), 6))
    )
    row.interval_covered = bool(
        row.range_lo is not None
        and row.range_hi is not None
        and float(row.range_lo) <= low
        and h <= float(row.range_hi)
    )
    row.close_covered = bool(
        row.close_lo is not None and row.close_hi is not None and float(row.close_lo) <= c <= float(row.close_hi)
    )
    row.status = "SCORED"
    row.scored_at = utc_now()
    return row


async def score_pending(db: AsyncSession, broker: BrokerAdapter, *, now: datetime | None = None) -> int:
    """Score every PENDING prediction whose target candle has closed."""
    now_utc = to_utc(now or utc_now())
    pending = (await db.scalars(select(NextCandlePrediction).where(NextCandlePrediction.status == "PENDING"))).all()
    scored = 0
    from app.market_data.ingestion.service import MarketDataService

    svc = MarketDataService(broker)
    candle_cache: dict[tuple[str, str], dict[datetime, BrokerCandle]] = {}
    for row in pending:
        step = TIMEFRAME_MINUTES.get(row.timeframe, 5)
        target_end = to_utc(row.target_candle_start) + timedelta(minutes=step)
        if now_utc < target_end:
            continue
        key = (row.symbol, row.timeframe)
        if key not in candle_cache:
            try:
                _inst, candles = await svc.get_candles(db, row.symbol, timeframe=row.timeframe, limit=500)
            except Exception as exc:
                logger.warning("next_candle_score_fetch_failed", symbol=row.symbol, error=str(exc))
                candles = []
            candle_cache[key] = {to_utc(c.candle_ts_utc): c for c in candles}
        outcome = candle_cache[key].get(to_utc(row.target_candle_start))
        if outcome is None:
            outcome = await _recorded_outcome(db, row)
        if outcome is None:
            # Tolerate small broker timestamp offsets within the target bar.
            target_start = to_utc(row.target_candle_start)
            outcome = next(
                (
                    c
                    for ts, c in candle_cache[key].items()
                    if target_start <= ts < target_start + timedelta(minutes=step)
                ),
                None,
            )
        if outcome is None:
            continue  # outcome bar not recorded yet; retry next cycle
        score_prediction(row, outcome)
        if row.status == "SCORED":
            scored += 1
    if scored:
        await db.commit()
    return scored


async def _recorded_outcome(db: AsyncSession, row: NextCandlePrediction) -> BrokerCandle | None:
    from app.core.config import DataProvenance
    from app.models.market import Instrument, MarketCandle

    inst = await db.scalar(
        select(Instrument).where(
            Instrument.underlying_name == row.symbol,
            Instrument.instrument_type == "INDEX",
            Instrument.is_active.is_(True),
        )
    )
    if inst is None:
        return None
    step = TIMEFRAME_MINUTES.get(row.timeframe, 5)
    target_start = to_utc(row.target_candle_start)
    recorded = await db.scalar(
        select(MarketCandle)
        .where(
            MarketCandle.instrument_id == inst.id,
            MarketCandle.timeframe == row.timeframe,
            MarketCandle.candle_ts >= target_start,
            MarketCandle.candle_ts < target_start + timedelta(minutes=step),
        )
        .order_by(MarketCandle.candle_ts.asc())
        .limit(1)
    )
    if recorded is None:
        return None
    return BrokerCandle(
        candle_ts_utc=to_utc(recorded.candle_ts),
        open_price=recorded.open_price,
        high_price=recorded.high_price,
        low_price=recorded.low_price,
        close_price=recorded.close_price,
        volume=int(recorded.volume or 0),
        open_interest=recorded.open_interest,
        provenance=DataProvenance(recorded.provenance)
        if recorded.provenance in DataProvenance.__members__
        else DataProvenance.DELAYED,
    )


async def latest_prediction(
    db: AsyncSession, symbol: str, timeframe: str, *, now: datetime | None = None
) -> NextCandlePrediction | None:
    now_utc = to_utc(now or utc_now())
    step = TIMEFRAME_MINUTES.get(timeframe, 5)
    row = await db.scalar(
        select(NextCandlePrediction)
        .where(
            NextCandlePrediction.symbol == symbol,
            NextCandlePrediction.timeframe == timeframe,
            NextCandlePrediction.target_candle_start >= now_utc - timedelta(minutes=step),
        )
        .order_by(NextCandlePrediction.target_candle_start.asc())
        .limit(1)
    )
    if row is not None:
        return row
    return await db.scalar(
        select(NextCandlePrediction)
        .where(NextCandlePrediction.symbol == symbol, NextCandlePrediction.timeframe == timeframe)
        .order_by(desc(NextCandlePrediction.target_candle_start))
        .limit(1)
    )


# ------------------------------------------------------------- Phase 4 ML
def _dataset(bars: list[BrokerCandle], timeframe: str) -> tuple[np.ndarray, np.ndarray]:
    """Walk-forward dataset: features at i, outcome class of bar i+1."""
    highs = np.array([float(b.high_price) for b in bars])
    lows = np.array([float(b.low_price) for b in bars])
    closes = np.array([float(b.close_price) for b in bars])
    opens = np.array([float(b.open_price) for b in bars])
    atr_arr = compute_atr_wilder(highs, lows, closes, 14)
    class_idx = {"up": 0, "flat": 1, "down": 2}
    xs: list[list[float]] = []
    ys: list[int] = []
    for i in range(MIN_HISTORY_BARS, len(bars) - 1):
        if to_ist(bars[i + 1].candle_ts_utc).date() != to_ist(bars[i].candle_ts_utc).date():
            continue
        atr = float(atr_arr[i])
        if not math.isfinite(atr) or atr <= 0:
            continue
        feats = extract_features(bars[max(0, i - 119) : i + 1], timeframe, {})
        xs.append([float(feats.get(k) or 0.0) for k in _FEATURE_KEYS])
        ys.append(class_idx[outcome_class(float(opens[i + 1]), float(closes[i + 1]), atr)])
    return np.array(xs, dtype=float), np.array(ys, dtype=int)


async def train_ml_model(
    db: AsyncSession,
    broker: BrokerAdapter,
    symbol: str,
    timeframe: str,
    *,
    bars_override: list[BrokerCandle] | None = None,
) -> dict[str, Any]:
    """LightGBM walk-forward + isotonic calibration, skill-vs-base-rate gate.

    Thin history returns INSUFFICIENT_HISTORY honestly and v1 stays active.
    The model activates only if out-of-sample Brier beats base rates.
    """
    sym, tf = validate_symbol_timeframe(symbol, timeframe)
    if bars_override is not None:
        bars = sorted(bars_override, key=lambda c: c.candle_ts_utc)
    else:
        bars = await _load_recorded_bars(db, sym, tf)
    bars = bars[-6000:]  # bounded training window; older bars add cost, not signal
    sessions = {to_ist(b.candle_ts_utc).date() for b in bars}
    x, y = (
        _dataset(bars, tf)
        if len(bars) > MIN_HISTORY_BARS + 1
        else (np.empty((0, len(_FEATURE_KEYS))), np.empty(0, dtype=int))
    )
    n = int(len(y))

    async def _persist(status: str, active: bool, metrics: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        state = NextCandleCalibrationState(
            symbol=sym,
            timeframe=tf,
            model_version=f"lgbm-{tf}-1",
            status=status,
            active=active,
            n_samples=n,
            metrics=metrics,
            params=params,
        )
        if active:
            prior = (
                await db.scalars(
                    select(NextCandleCalibrationState).where(
                        NextCandleCalibrationState.symbol == sym,
                        NextCandleCalibrationState.timeframe == tf,
                        NextCandleCalibrationState.active.is_(True),
                    )
                )
            ).all()
            for old in prior:
                old.active = False
        db.add(state)
        await db.commit()
        return {
            "symbol": sym,
            "timeframe": tf,
            "status": status,
            "active": active,
            "n_samples": n,
            "sessions": len(sessions),
            "metrics": metrics,
            "model_version": state.model_version,
        }

    if n < MIN_ML_SAMPLES or len(sessions) < 10:
        return await _persist(
            "INSUFFICIENT_HISTORY",
            False,
            {
                "reason": f"{n} samples / {len(sessions)} sessions; need >={MIN_ML_SAMPLES} samples and >=10 sessions",
                "v1_remains_active": True,
            },
            {},
        )

    try:
        import lightgbm as lgb
    except Exception as exc:  # pragma: no cover - dependency present in stack
        return await _persist("UNAVAILABLE", False, {"reason": f"lightgbm unavailable: {exc}"}, {})

    from app.generator.calibration import apply_calibration, fit_isotonic

    # Expanding-window walk-forward, 3 folds; purge 1 bar at each boundary.
    fold_bounds = [int(n * f) for f in (0.5, 0.7, 0.85, 1.0)]
    oos_probs = np.zeros((n, 3))
    oos_mask = np.zeros(n, dtype=bool)
    for fold in range(3):
        train_end, test_end = fold_bounds[fold], fold_bounds[fold + 1]
        model = lgb.LGBMClassifier(
            n_estimators=200,
            learning_rate=0.05,
            num_leaves=15,
            min_child_samples=40,
            subsample=0.8,
            colsample_bytree=0.8,
            verbose=-1,
        )
        model.fit(x[: train_end - 1], y[: train_end - 1])
        oos_probs[train_end:test_end] = model.predict_proba(x[train_end:test_end])
        oos_mask[train_end:test_end] = True

    classes = ("up", "flat", "down")
    y_oos = y[oos_mask]
    raw = oos_probs[oos_mask]
    # Isotonic calibration per class (POP calibration code), fit on first
    # half of OOS, evaluated on second half to avoid in-sample flattery.
    half = len(y_oos) // 2
    blocks: dict[str, list[list[float]]] = {}
    calibrated = np.zeros_like(raw)
    for ci, cls in enumerate(classes):
        blocks[cls] = fit_isotonic(
            [float(p * 100.0) for p in raw[:half, ci]],
            [1 if int(v) == ci else 0 for v in y_oos[:half]],
        )
        for j in range(len(raw)):
            calibrated[j, ci] = (
                apply_calibration(float(raw[j, ci] * 100.0), method="ISOTONIC", params={"blocks": blocks[cls]}) / 100.0
            )
    calibrated = np.clip(calibrated, 1e-4, None)
    calibrated = calibrated / calibrated.sum(axis=1, keepdims=True)

    eval_probs = calibrated[half:]
    eval_y = y_oos[half:]
    base_rates = np.array([float(np.mean(y == ci)) for ci in range(3)])
    model_brier = float(
        np.mean([brier_multiclass(*eval_probs[j], classes[int(eval_y[j])]) for j in range(len(eval_y))])
    )
    base_brier = float(np.mean([brier_multiclass(*base_rates, classes[int(v)]) for v in eval_y]))
    metrics = {
        "oos_samples": int(len(eval_y)),
        "model_brier": round(model_brier, 4),
        "base_rate_brier": round(base_brier, 4),
        "skill_vs_base_rate": round(base_brier - model_brier, 4),
        "calibration": "isotonic-per-class (POP calibration)",
        "walk_forward_folds": 3,
    }
    if model_brier >= base_brier * 0.99:
        return await _persist("NO_SKILL", False, {**metrics, "v1_remains_active": True}, {})

    final_model = lgb.LGBMClassifier(
        n_estimators=200,
        learning_rate=0.05,
        num_leaves=15,
        min_child_samples=40,
        subsample=0.8,
        colsample_bytree=0.8,
        verbose=-1,
    )
    final_model.fit(x, y)
    params = {
        "feature_keys": list(_FEATURE_KEYS),
        "isotonic_blocks": blocks,
        "model_text": final_model.booster_.model_to_string(),
    }
    return await _persist("TRAINED", True, metrics, params)


async def _load_recorded_bars(db: AsyncSession, symbol: str, timeframe: str, limit: int = 20000) -> list[BrokerCandle]:
    from app.core.config import DataProvenance
    from app.models.market import Instrument, MarketCandle

    inst = await db.scalar(
        select(Instrument).where(
            Instrument.underlying_name == symbol,
            Instrument.instrument_type == "INDEX",
            Instrument.is_active.is_(True),
        )
    )
    if inst is None:
        return []
    rows = (
        await db.scalars(
            select(MarketCandle)
            .where(MarketCandle.instrument_id == inst.id, MarketCandle.timeframe == timeframe)
            .order_by(desc(MarketCandle.candle_ts))
            .limit(limit)
        )
    ).all()
    return [
        BrokerCandle(
            candle_ts_utc=to_utc(r.candle_ts),
            open_price=r.open_price,
            high_price=r.high_price,
            low_price=r.low_price,
            close_price=r.close_price,
            volume=int(r.volume or 0),
            open_interest=r.open_interest,
            provenance=DataProvenance(r.provenance)
            if r.provenance in DataProvenance.__members__
            else DataProvenance.DELAYED,
        )
        for r in reversed(rows)
    ]


async def _ml_probabilities(
    db: AsyncSession, symbol: str, timeframe: str, features: dict[str, Any]
) -> tuple[float, float, float, str] | None:
    state = await db.scalar(
        select(NextCandleCalibrationState)
        .where(
            NextCandleCalibrationState.symbol == symbol,
            NextCandleCalibrationState.timeframe == timeframe,
            NextCandleCalibrationState.active.is_(True),
        )
        .order_by(desc(NextCandleCalibrationState.trained_at))
        .limit(1)
    )
    if state is None or not (state.params or {}).get("model_text"):
        return None
    try:
        import lightgbm as lgb

        from app.generator.calibration import apply_calibration

        booster = lgb.Booster(model_str=str(state.params["model_text"]))
        keys = state.params.get("feature_keys") or list(_FEATURE_KEYS)
        vector = np.array([[float(features.get(k) or 0.0) for k in keys]], dtype=float)
        raw = booster.predict(vector)[0]
        blocks = state.params.get("isotonic_blocks") or {}
        probs = []
        for ci, cls in enumerate(("up", "flat", "down")):
            probs.append(
                apply_calibration(float(raw[ci] * 100.0), method="ISOTONIC", params={"blocks": blocks.get(cls) or []})
                / 100.0
            )
        total = sum(probs) or 1.0
        p_up, p_flat, p_down = (round(p / total, 4) for p in probs)
        return p_up, p_flat, round(1.0 - p_up - p_flat, 4), state.model_version
    except Exception as exc:
        logger.warning("next_candle_ml_predict_failed", symbol=symbol, error=str(exc))
        return None


async def run_next_candle_cycle(db: AsyncSession, broker: BrokerAdapter) -> dict[str, Any]:
    """Scheduler cycle: score closed targets, generate upcoming predictions."""
    scored = await score_pending(db, broker)
    generated: list[str] = []
    now_ist = to_ist(utc_now())
    if is_nse_trading_day(now_ist.date()) and _SESSION_OPEN <= now_ist.time() < _SESSION_LAST_BAR_END:
        for symbol in SUPPORTED_SYMBOLS:
            for tf in SUPPORTED_TIMEFRAMES:
                try:
                    row = await generate_prediction(db, broker, symbol, tf)
                    generated.append(f"{symbol}:{tf}:{row.status}")
                except Exception as exc:
                    logger.warning("next_candle_generate_failed", symbol=symbol, timeframe=tf, error=str(exc))
    return {"scored": scored, "generated": generated}
