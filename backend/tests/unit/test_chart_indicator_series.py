"""Indicator series maths vs reference vectors + bundle consistency."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest

from app.brokers.base import BrokerCandle
from app.core.config import DataProvenance
from app.core.exceptions import ValidationError
from app.indicators.engine import calculate_indicators, compute_ema_series, compute_rsi_wilder
from app.indicators.series import compute_indicator_series, parse_indicator_set, warmup_bars


def _candles(closes: list[float], volume: int = 1000) -> list[BrokerCandle]:
    start = datetime(2026, 12, 22, 3, 45, tzinfo=UTC)  # 09:15 IST
    bars = []
    for i, close in enumerate(closes):
        open_p = closes[i - 1] if i else close
        bars.append(
            BrokerCandle(
                candle_ts_utc=start + timedelta(minutes=5 * i),
                open_price=Decimal(str(open_p)),
                high_price=Decimal(str(max(open_p, close) + 2)),
                low_price=Decimal(str(min(open_p, close) - 2)),
                close_price=Decimal(str(close)),
                volume=volume + i * 10,
                provenance=DataProvenance.PAPER,
            )
        )
    return bars


def test_parse_indicator_set_contract_grammar() -> None:
    specs = parse_indicator_set(
        "ema:9,ema:20,sma:50,rsi:14,macd:12:26:9,supertrend:10:3,bollinger:20:2,vwap,vwap_bands:1:2,atr:14,volume_ma:20"
    )
    assert [s[0] for s in specs] == [
        "ema",
        "ema",
        "sma",
        "rsi",
        "macd",
        "supertrend",
        "bollinger",
        "vwap",
        "vwap_bands",
        "atr",
        "volume_ma",
    ]
    assert warmup_bars(specs) > 0
    with pytest.raises(ValidationError):
        parse_indicator_set("ema:1")
    with pytest.raises(ValidationError):
        parse_indicator_set("unknown:5")
    with pytest.raises(ValidationError):
        parse_indicator_set("macd:26:12:9")


def test_ema_series_reference_vector() -> None:
    # EMA(span=3, adjust=False) seeded at first value: k=0.5
    # [10, 0.5*12+0.5*10=11, 0.5*14+0.5*11=12.5, 0.5*13+0.5*12.5=12.75]
    values = compute_ema_series(np.array([10.0, 12.0, 14.0, 13.0]), 3)
    assert values.tolist() == pytest.approx([10.0, 11.0, 12.5, 12.75])


def test_rsi_series_extremes() -> None:
    rising = compute_rsi_wilder(np.arange(1.0, 40.0), 14)
    assert rising[-1] == pytest.approx(100.0)
    falling = compute_rsi_wilder(np.arange(40.0, 1.0, -1.0), 14)
    assert falling[-1] == pytest.approx(0.0)
    assert np.isnan(rising[13])  # warm-up stays NaN, never fabricated


def test_series_last_value_matches_bundle() -> None:
    closes = [25000 + 15 * np.sin(i / 4.0) + i * 1.5 for i in range(160)]
    candles = _candles([float(c) for c in closes])
    specs = parse_indicator_set(
        "ema:9,ema:20,rsi:14,macd:12:26:9,supertrend:10:3,bollinger:20:2,vwap,vwap_bands:1:2,atr:14"
    )
    series = compute_indicator_series(candles, specs, display_limit=100)
    bundle = calculate_indicators(candles, timeframe="5m")

    assert series["ema:9"][-1]["value"] == pytest.approx(float(bundle.ema_9), abs=0.01)
    assert series["ema:20"][-1]["value"] == pytest.approx(float(bundle.ema_20), abs=0.01)
    assert series["rsi:14"][-1]["value"] == pytest.approx(float(bundle.rsi_14), abs=0.01)
    assert series["macd:12:26:9"]["macd"][-1]["value"] == pytest.approx(float(bundle.macd), abs=0.001)
    assert series["macd:12:26:9"]["signal"][-1]["value"] == pytest.approx(float(bundle.macd_signal), abs=0.001)
    assert series["bollinger:20:2"]["upper"][-1]["value"] == pytest.approx(float(bundle.bb_upper), abs=0.01)
    assert series["bollinger:20:2"]["lower"][-1]["value"] == pytest.approx(float(bundle.bb_lower), abs=0.01)
    assert series["vwap"][-1]["value"] == pytest.approx(float(bundle.vwap), abs=0.01)
    assert series["vwap_bands:1:2"]["upper1"][-1]["value"] == pytest.approx(float(bundle.vwap_upper_1sd), abs=0.01)
    assert series["atr:14"][-1]["value"] == pytest.approx(float(bundle.atr_14), abs=0.01)
    assert series["supertrend:10:3"][-1]["value"] == pytest.approx(float(bundle.supertrend), abs=0.01)
    assert series["supertrend:10:3"][-1]["direction"] == bundle.supertrend_direction
    # Display window honoured: at most display_limit points, warm-up hidden.
    assert len(series["ema:9"]) == 100


def test_sma_and_volume_ma_reference() -> None:
    candles = _candles([float(100 + i) for i in range(30)])
    series = compute_indicator_series(candles, parse_indicator_set("sma:10,volume_ma:5"), display_limit=30)
    # SMA10 of closes 120..129 = 124.5
    assert series["sma:10"][-1]["value"] == pytest.approx(124.5)
    # Volumes 1250,1260,1270,1280,1290 -> mean 1270
    assert series["volume_ma:5"][-1]["value"] == pytest.approx(1270.0)


def test_bollinger_middle_is_sma_and_bands_symmetric() -> None:
    candles = _candles([100.0 + (i % 5) for i in range(60)])
    series = compute_indicator_series(candles, parse_indicator_set("bollinger:20:2,sma:20"), display_limit=60)
    bb = series["bollinger:20:2"]
    assert bb["middle"][-1]["value"] == pytest.approx(series["sma:20"][-1]["value"])
    assert bb["upper"][-1]["value"] - bb["middle"][-1]["value"] == pytest.approx(
        bb["middle"][-1]["value"] - bb["lower"][-1]["value"]
    )
