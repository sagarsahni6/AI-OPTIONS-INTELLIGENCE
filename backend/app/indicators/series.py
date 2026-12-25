"""Chart indicator series built on the existing engine maths.

Parses the ``set`` query grammar (``ema:9,sma:50,rsi:14,macd:12:26:9,
supertrend:10:3,bollinger:20:2,vwap,vwap_bands:1:2,atr:14,volume_ma:20``)
and returns per-bar series.  Every formula delegates to
``app.indicators.engine`` (EMA/RSI/ATR/Supertrend/VWAP) or mirrors the
exact expression ``calculate_indicators`` uses (MACD = EMA12-EMA26 with
EMA9 signal; Bollinger = rolling mean ± k·population-std), so a series'
last point equals the bundle's last value on the same candles.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from app.brokers.base import BrokerCandle
from app.core.exceptions import ValidationError
from app.indicators.engine import (
    compute_atr_wilder,
    compute_ema_series,
    compute_rsi_wilder,
    compute_supertrend_series,
    compute_vwap_bands_series,
)

DEFAULT_SET = "ema:9,ema:20,vwap"
_MAX_SPECS = 16


def parse_indicator_set(raw: str | None) -> list[tuple[str, tuple[float, ...]]]:
    """Parse/validate the ``set`` grammar; raises ValidationError (422)."""
    text = (raw or DEFAULT_SET).strip()
    if not text:
        text = DEFAULT_SET
    specs: list[tuple[str, tuple[float, ...]]] = []
    for token in text.split(","):
        token = token.strip().lower()
        if not token:
            continue
        parts = token.split(":")
        name = parts[0]
        try:
            params = tuple(float(p) for p in parts[1:])
        except ValueError as exc:
            raise ValidationError(f"Invalid indicator spec '{token}'", code="INVALID_INDICATOR_SET") from exc
        _validate_spec(name, params, token)
        specs.append((name, params))
    if not specs:
        raise ValidationError("Indicator set is empty", code="INVALID_INDICATOR_SET")
    if len(specs) > _MAX_SPECS:
        raise ValidationError(f"At most {_MAX_SPECS} indicators per request", code="INVALID_INDICATOR_SET")
    return specs


def _validate_spec(name: str, params: tuple[float, ...], token: str) -> None:
    def _period(value: float) -> bool:
        return value == int(value) and 2 <= value <= 500

    ok = True
    if name in {"ema", "sma", "rsi", "atr", "volume_ma"}:
        ok = len(params) == 1 and _period(params[0])
    elif name == "macd":
        ok = len(params) == 3 and all(_period(p) for p in params) and params[0] < params[1]
    elif name == "supertrend":
        ok = len(params) == 2 and _period(params[0]) and 0.1 <= params[1] <= 20
    elif name == "bollinger":
        ok = len(params) == 2 and _period(params[0]) and 0.1 <= params[1] <= 10
    elif name == "vwap":
        ok = len(params) == 0
    elif name == "vwap_bands":
        ok = len(params) in {0, 2} and all(0.1 <= p <= 10 for p in params)
    else:
        raise ValidationError(f"Unknown indicator '{name}'", code="INVALID_INDICATOR_SET")
    if not ok:
        raise ValidationError(f"Invalid indicator spec '{token}'", code="INVALID_INDICATOR_SET")


def spec_key(name: str, params: tuple[float, ...]) -> str:
    if not params:
        return name
    rendered = ":".join(str(int(p)) if p == int(p) else str(p) for p in params)
    return f"{name}:{rendered}"


def warmup_bars(specs: list[tuple[str, tuple[float, ...]]]) -> int:
    """Extra bars to fetch before the displayed window for warm-up."""
    need = 0
    for name, params in specs:
        if name in {"ema", "sma", "volume_ma", "bollinger"}:
            need = max(need, int(params[0]) * 3)
        elif name in {"rsi", "atr"}:
            need = max(need, int(params[0]) * 4)
        elif name == "macd":
            need = max(need, int(params[1]) * 3 + int(params[2]) * 2)
        elif name == "supertrend":
            need = max(need, int(params[0]) * 4)
    return min(need, 500)


def _points(bars: list[BrokerCandle], values: np.ndarray, start_idx: int) -> list[dict[str, Any]]:
    return [
        {"time": bars[i].candle_ts_utc.isoformat(), "value": round(float(values[i]), 4)}
        for i in range(start_idx, len(bars))
        if i < len(values) and math.isfinite(float(values[i]))
    ]


def compute_indicator_series(
    candles: list[BrokerCandle],
    specs: list[tuple[str, tuple[float, ...]]],
    *,
    display_limit: int,
) -> dict[str, Any]:
    """Series for the last ``display_limit`` bars; maths run on all bars."""
    bars = sorted(candles, key=lambda c: c.candle_ts_utc)
    if not bars:
        return {}
    start_idx = max(0, len(bars) - display_limit)
    highs = np.array([float(b.high_price) for b in bars], dtype=float)
    lows = np.array([float(b.low_price) for b in bars], dtype=float)
    closes = np.array([float(b.close_price) for b in bars], dtype=float)
    volumes = np.array([float(b.volume) for b in bars], dtype=float)
    close_series = pd.Series(closes)
    out: dict[str, Any] = {}
    vwap_bands: dict[str, np.ndarray] | None = None

    for name, params in specs:
        key = spec_key(name, params)
        if name == "ema":
            out[key] = _points(bars, compute_ema_series(closes, int(params[0])), start_idx)
        elif name == "sma":
            out[key] = _points(bars, close_series.rolling(int(params[0])).mean().to_numpy(), start_idx)
        elif name == "rsi":
            out[key] = _points(bars, compute_rsi_wilder(closes, int(params[0])), start_idx)
        elif name == "atr":
            out[key] = _points(bars, compute_atr_wilder(highs, lows, closes, int(params[0])), start_idx)
        elif name == "volume_ma":
            vol_ma = pd.Series(volumes).rolling(int(params[0])).mean().to_numpy()
            out[key] = _points(bars, vol_ma, start_idx)
        elif name == "macd":
            fast, slow, signal_p = (int(p) for p in params)
            macd_line = compute_ema_series(closes, fast) - compute_ema_series(closes, slow)
            signal = compute_ema_series(macd_line, signal_p)
            out[key] = {
                "macd": _points(bars, macd_line, start_idx),
                "signal": _points(bars, signal, start_idx),
                "histogram": _points(bars, macd_line - signal, start_idx),
            }
        elif name == "bollinger":
            period, mult = int(params[0]), params[1]
            # Same expression as calculate_indicators (population std).
            middle = close_series.rolling(period).mean().to_numpy()
            std = close_series.rolling(period).std(ddof=0).to_numpy()
            out[key] = {
                "upper": _points(bars, middle + mult * std, start_idx),
                "middle": _points(bars, middle, start_idx),
                "lower": _points(bars, middle - mult * std, start_idx),
            }
        elif name == "supertrend":
            values, directions = compute_supertrend_series(
                highs, lows, closes, period=int(params[0]), multiplier=params[1]
            )
            out[key] = [
                {
                    "time": bars[i].candle_ts_utc.isoformat(),
                    "value": round(float(values[i]), 4),
                    "direction": directions[i],
                }
                for i in range(start_idx, len(bars))
                if math.isfinite(float(values[i]))
            ]
        elif name in {"vwap", "vwap_bands"}:
            if vwap_bands is None:
                vwap_bands = compute_vwap_bands_series(bars, highs, lows, closes, volumes)
            if name == "vwap":
                out[key] = _points(bars, vwap_bands["vwap"], start_idx)
            else:
                # Contract shape is fixed ±1σ/±2σ; custom multipliers scale
                # the stored 1σ distance from VWAP.
                m1, m2 = params if len(params) == 2 else (1.0, 2.0)
                sd = vwap_bands["upper1"] - vwap_bands["vwap"]
                out[key] = {
                    "vwap": _points(bars, vwap_bands["vwap"], start_idx),
                    "upper1": _points(bars, vwap_bands["vwap"] + m1 * sd, start_idx),
                    "lower1": _points(bars, vwap_bands["vwap"] - m1 * sd, start_idx),
                    "upper2": _points(bars, vwap_bands["vwap"] + m2 * sd, start_idx),
                    "lower2": _points(bars, vwap_bands["vwap"] - m2 * sd, start_idx),
                }
    return out
