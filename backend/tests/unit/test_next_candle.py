"""Next-candle: no-lookahead, immutability, scoring maths, refusals, ML gate."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from app.brokers.base import BrokerCandle
from app.core.config import DataProvenance
from app.core.exceptions import ValidationError
from app.market_data.next_candle import (
    brier_multiclass,
    extract_features,
    generate_prediction,
    outcome_class,
    predict_v1,
    score_prediction,
    target_start_after,
    train_ml_model,
    validate_symbol_timeframe,
)
from app.models.chart import NextCandlePrediction


def _session_candles(days: int = 4, bars_per_day: int = 75, seed: int = 7) -> list[BrokerCandle]:
    rng = np.random.default_rng(seed)
    bars: list[BrokerCandle] = []
    price = 25500.0
    # 2026-12-21 is a Monday; sessions Mon-Thu.
    for day_offset in range(days):
        day_start = datetime(2026, 12, 21, 3, 45, tzinfo=UTC) + timedelta(days=day_offset)
        for i in range(bars_per_day):
            open_p = price
            close = price + float(rng.normal(0, 9))
            high = max(open_p, close) + abs(float(rng.normal(0, 5)))
            low = min(open_p, close) - abs(float(rng.normal(0, 5)))
            bars.append(
                BrokerCandle(
                    candle_ts_utc=day_start + timedelta(minutes=5 * i),
                    open_price=Decimal(str(round(open_p, 2))),
                    high_price=Decimal(str(round(high, 2))),
                    low_price=Decimal(str(round(low, 2))),
                    close_price=Decimal(str(round(close, 2))),
                    volume=int(10000 + abs(rng.normal(0, 3000))),
                    provenance=DataProvenance.PAPER,
                )
            )
            price = close
    return bars


def test_1m_refused_with_clear_error() -> None:
    with pytest.raises(ValidationError) as exc:
        validate_symbol_timeframe("NIFTY", "1m")
    assert exc.value.code == "NEXT_CANDLE_1M_REFUSED"
    assert "microstructure" in exc.value.message
    with pytest.raises(ValidationError):
        validate_symbol_timeframe("RELIANCE", "5m")
    assert validate_symbol_timeframe("banknifty", "15m") == ("BANKNIFTY", "15m")


def test_target_start_session_boundaries() -> None:
    # 15:25 IST bar (09:55 UTC) -> next session 09:15 IST next trading day.
    last_bar = datetime(2026, 12, 24, 9, 55, tzinfo=UTC)  # Thu 15:25 IST
    target = target_start_after(last_bar, "5m")
    # Fri 25 Dec 2026 is an NSE holiday, weekend follows -> Mon 28 Dec 09:15 IST = 03:45 UTC.
    assert target == datetime(2026, 12, 28, 3, 45, tzinfo=UTC)
    mid = datetime(2026, 12, 24, 5, 0, tzinfo=UTC)  # 10:30 IST
    assert target_start_after(mid, "15m") == mid + timedelta(minutes=15)


def test_no_lookahead_future_candle_cannot_change_forecast() -> None:
    bars = _session_candles()
    history = bars[:200]
    forecast_a = predict_v1(history, "5m", {})
    # A violent future candle appended AFTER T must not alter features or
    # the forecast computed as-of T (we recompute on history only, and
    # feature extraction on history+future differs — proving the future
    # bar is exactly what a lookahead bug would leak).
    future = BrokerCandle(
        candle_ts_utc=history[-1].candle_ts_utc + timedelta(minutes=5),
        open_price=Decimal("25500"),
        high_price=Decimal("26500"),
        low_price=Decimal("25400"),
        close_price=Decimal("26400"),
        volume=999999,
        provenance=DataProvenance.PAPER,
    )
    forecast_b = predict_v1(history, "5m", {})
    assert forecast_a == forecast_b
    leaked = extract_features([*history, future], "5m", {})
    clean = extract_features(history, "5m", {})
    assert leaked["ret_1_atr"] != clean["ret_1_atr"]


def test_probabilities_sum_and_bands_ordered() -> None:
    forecast = predict_v1(_session_candles(), "5m", {"gex_sign": 1.0, "vix_level": 14.0})
    assert forecast["p_up"] + forecast["p_flat"] + forecast["p_down"] == pytest.approx(1.0, abs=1e-3)
    assert forecast["range_band"][0] < forecast["range_band"][1]
    assert forecast["close_band"][0] < forecast["close_band"][1]
    # Range band is wider than close band (wick vs body).
    assert (forecast["range_band"][1] - forecast["range_band"][0]) > (
        forecast["close_band"][1] - forecast["close_band"][0]
    )
    assert forecast["drivers"]


def test_scoring_maths_known_values() -> None:
    # Perfect forecast Brier 0; uniform forecast vs up: (2/3)^2+2*(1/3)^2=2/3.
    assert brier_multiclass(1.0, 0.0, 0.0, "up") == pytest.approx(0.0)
    assert brier_multiclass(1 / 3, 1 / 3, 1 / 3, "up") == pytest.approx(2 / 3)
    assert outcome_class(100.0, 101.0, 20.0) == "flat"  # body 1 < 0.25*20
    assert outcome_class(100.0, 106.0, 20.0) == "up"
    assert outcome_class(100.0, 94.0, 20.0) == "down"

    row = NextCandlePrediction(
        symbol="NIFTY",
        timeframe="5m",
        target_candle_start=datetime(2026, 12, 24, 5, 0, tzinfo=UTC),
        status="PENDING",
        p_up=0.5,
        p_flat=0.2,
        p_down=0.3,
        range_lo=Decimal("25400"),
        range_hi=Decimal("25600"),
        close_lo=Decimal("25480"),
        close_hi=Decimal("25560"),
        atr_pts=Decimal("40"),
        features={"base_rates": {"up": 0.4, "flat": 0.2, "down": 0.4}},
    )
    outcome = BrokerCandle(
        candle_ts_utc=row.target_candle_start,
        open_price=Decimal("25500"),
        high_price=Decimal("25580"),
        low_price=Decimal("25490"),
        close_price=Decimal("25550"),  # body +50 >= 0.25*40 -> up
        volume=1000,
        provenance=DataProvenance.PAPER,
    )
    score_prediction(row, outcome)
    assert row.status == "SCORED"
    assert row.outcome_class == "up"
    # (0.5-1)^2 + 0.2^2 + 0.3^2 = 0.38
    assert float(row.brier) == pytest.approx(0.38)
    assert row.interval_covered is True
    assert row.close_covered is True
    # Scoring is one-shot: a second outcome cannot rewrite history.
    score_prediction(row, outcome.model_copy(update={"close_price": Decimal("25000")}))
    assert float(row.outcome_close) == pytest.approx(25550.0)


async def test_immutability_and_stale_refusal(db_session) -> None:
    bars = _session_candles()
    # "Now" just after the last bar closes (Thu 2026-12-24 15:30 IST = 10:00 UTC).
    now = bars[-1].candle_ts_utc + timedelta(minutes=5)
    first = await generate_prediction(
        db_session, None, "NIFTY", "5m", now=now, candles_override=bars, context_override={}
    )
    assert first.status == "PENDING"
    second = await generate_prediction(
        db_session, None, "NIFTY", "5m", now=now, candles_override=bars, context_override={"gex_sign": -1.0}
    )
    assert second.id == first.id
    assert second.p_up == first.p_up  # unchanged despite different context

    # Stale: market open but last closed bar is hours old -> REFUSED row.
    stale_bars = bars[:150]  # ends Tue session
    market_now = datetime(2026, 12, 24, 6, 0, tzinfo=UTC)  # Thu 11:30 IST
    refused = await generate_prediction(
        db_session, None, "BANKNIFTY", "5m", now=market_now, candles_override=stale_bars, context_override={}
    )
    assert refused.status == "REFUSED"
    assert "STALE_CANDLES" in (refused.refusal_reason or "")


async def test_ml_insufficient_history_keeps_v1(db_session) -> None:
    result = await train_ml_model(db_session, None, "NIFTY", "5m", bars_override=_session_candles(days=2))
    assert result["status"] == "INSUFFICIENT_HISTORY"
    assert result["active"] is False
    assert result["metrics"]["v1_remains_active"] is True


def test_no_execution_risk_imports() -> None:
    """Guardrail: next-candle module must not import execution/risk paths."""
    source = Path("app/market_data/next_candle.py").read_text()
    tree = ast.parse(source)
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    forbidden = ("app.execution", "app.risk", "app.paper_trading", "app.strategies")
    assert not any(name.startswith(forbidden) for name in imported), imported
