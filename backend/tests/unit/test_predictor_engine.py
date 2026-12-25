"""Tomorrow Market Predictor: calendar, rule model, scoring, training gate."""

from __future__ import annotations

from datetime import date, datetime, time

import pytest

from app.core.time_utils import IST
from app.predictor.calendar import (
    next_session_date,
    next_trading_day,
    prev_trading_day,
    scheduler_kind_due,
    target_date_for,
)
from app.predictor.engine import (
    brier_score,
    classify_move,
    compute_forecast,
    fit_temperature_calibration,
    score_forecast,
    training_readiness,
    walk_forward_splits,
)


def _ist(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=IST)


# ------------------------------------------------------------------ calendar


def test_holiday_weekend_target_is_monday_28_dec_2026() -> None:
    thu = date(2026, 12, 24)
    fri_holiday = date(2026, 12, 25)  # Christmas, NSE holiday
    mon = date(2026, 12, 28)
    assert next_trading_day(thu) == mon
    assert prev_trading_day(mon) == thu
    # Evening forecast on Thu (and even on the Fri holiday) targets Mon.
    assert target_date_for("evening", _ist(thu, 16, 5)) == mon
    assert target_date_for("evening", _ist(fri_holiday, 16, 5)) == mon
    assert target_date_for("evening", _ist(date(2026, 12, 27), 18, 0)) == mon
    # Morning update on Mon targets Mon itself.
    assert target_date_for("morning", _ist(mon, 8, 45)) == mon
    assert next_session_date(_ist(fri_holiday, 10, 0)) == mon
    assert next_session_date(_ist(thu, 10, 0)) == thu
    assert next_session_date(_ist(thu, 16, 5)) == mon


def test_scheduler_windows() -> None:
    mon = date(2026, 12, 28)
    assert scheduler_kind_due(_ist(mon, 8, 45)) == "morning"
    assert scheduler_kind_due(_ist(mon, 9, 30)) is None
    assert scheduler_kind_due(_ist(mon, 16, 0)) == "evening"
    assert scheduler_kind_due(_ist(mon, 15, 0)) is None
    # No morning run on a holiday; evening still due (targets next session).
    assert scheduler_kind_due(_ist(date(2026, 12, 25), 8, 45)) is None
    assert scheduler_kind_due(_ist(date(2026, 12, 25), 16, 30)) == "evening"


# ------------------------------------------------------------------ model


def _features(**overrides: object) -> dict:
    base: dict = {
        "prev_day_return_pct": 0.4,
        "return_5d_pct": 1.2,
        "daily_atr_pct": 0.85,
        "mean_range_pct_14d": 0.9,
        "atm_iv_pct": 13.0,
        "breadth_score": 35.0,
        "india_vix": 13.5,
        "india_vix_change_pct": 1.0,
        "gex_dealer_regime": "POSITIVE_GAMMA_PINNING",
        "spot_vs_flip": "ABOVE",
        "gamma_flip": 25400.0,
        "pcr_oi": 1.1,
        "fii_net_cash_cr": 1200.0,
        "dii_net_cash_cr": 800.0,
        "fii_index_fut_net_contracts": 40000.0,
        "event_on_target_day": None,
        "gift_nifty_change_pct": None,
    }
    base.update(overrides)
    return base


def test_probabilities_sum_to_one_and_range_brackets_reference() -> None:
    out = compute_forecast(
        kind="evening",
        reference_close=25562.55,
        features=_features(),
        regime_probabilities={
            "TREND_UP": 0.45,
            "TREND_DOWN": 0.10,
            "RANGE": 0.30,
            "HIGH_VOL": 0.10,
            "EVENT": 0.05,
        },
        feature_completeness=0.9,
    )
    assert sum(out.direction.values()) == pytest.approx(1.0, abs=1e-6)
    assert sum(out.gap.values()) == pytest.approx(1.0, abs=1e-6)
    assert out.direction["up"] > out.direction["down"]
    assert out.range_low < 25562.55 < out.range_high
    assert 0.5 <= out.range_confidence <= 0.8
    assert out.regime == "TREND_UP"
    assert len(out.drivers) == 3


def test_bearish_inputs_flip_direction() -> None:
    out = compute_forecast(
        kind="evening",
        reference_close=25562.55,
        features=_features(
            return_5d_pct=-2.5,
            breadth_score=-60.0,
            fii_net_cash_cr=-6000.0,
            spot_vs_flip="BELOW",
            india_vix_change_pct=8.0,
        ),
        regime_probabilities={
            "TREND_UP": 0.05,
            "TREND_DOWN": 0.55,
            "RANGE": 0.20,
            "HIGH_VOL": 0.15,
            "EVENT": 0.05,
        },
        feature_completeness=0.9,
    )
    assert out.direction["down"] > out.direction["up"]
    assert out.regime == "TREND_DOWN"


def test_no_inputs_still_produces_honest_base_rate() -> None:
    out = compute_forecast(
        kind="morning",
        reference_close=25000.0,
        features={},
        regime_probabilities=None,
        feature_completeness=0.0,
    )
    assert sum(out.direction.values()) == pytest.approx(1.0, abs=1e-6)
    assert out.regime == "RANGE"
    assert len(out.drivers) == 3
    assert any("unavailable" in d for d in out.drivers)


def test_event_widens_distribution() -> None:
    calm = compute_forecast(
        kind="evening",
        reference_close=25000.0,
        features=_features(),
        regime_probabilities=None,
        feature_completeness=0.8,
    )
    event = compute_forecast(
        kind="evening",
        reference_close=25000.0,
        features=_features(event_on_target_day="RBI policy"),
        regime_probabilities={"TREND_UP": 0.2, "TREND_DOWN": 0.2, "RANGE": 0.1, "HIGH_VOL": 0.1, "EVENT": 0.4},
        feature_completeness=0.8,
    )
    assert event.sigma_pct > calm.sigma_pct
    assert event.direction["flat"] < calm.direction["flat"]


# ------------------------------------------------------------------ scoring


def test_classify_move_bands() -> None:
    assert classify_move(0.31) == "up"
    assert classify_move(0.3) == "flat"
    assert classify_move(-0.3) == "flat"
    assert classify_move(-0.31) == "down"


def test_brier_known_values() -> None:
    assert brier_score({"up": 1.0, "flat": 0.0, "down": 0.0}, "up") == 0.0
    assert brier_score({"up": 0.0, "flat": 0.0, "down": 1.0}, "up") == 2.0
    # (0.5-1)^2 + 0.3^2 + 0.2^2 = 0.25 + 0.09 + 0.04
    assert brier_score({"up": 0.5, "flat": 0.3, "down": 0.2}, "up") == pytest.approx(0.38)
    uniform = {"up": 1 / 3, "flat": 1 / 3, "down": 1 / 3}
    assert brier_score(uniform, "flat") == pytest.approx(2 / 3, abs=1e-6)


def test_score_forecast_known_values() -> None:
    result = score_forecast(
        direction={"up": 0.5, "flat": 0.3, "down": 0.2},
        gap={"up": 0.6, "flat": 0.25, "down": 0.15},
        range_low=24800.0,
        range_high=25200.0,
        reference_close=25000.0,
        actual_open=25125.0,  # +0.5% gap -> up
        actual_high=25180.0,
        actual_low=25050.0,
        actual_close=25200.0,  # +0.8% -> up
    )
    assert result["brier_direction"] == pytest.approx(0.38)
    assert result["range_hit"] is True
    assert result["gap_correct"] is True
    # (0.6-1)^2 + 0.25^2 + 0.15^2 = 0.16 + 0.0625 + 0.0225
    assert result["brier_gap"] == pytest.approx(0.245)
    assert result["actual"]["change_pct"] == pytest.approx(0.8)
    assert result["actual"]["gap_pct"] == pytest.approx(0.5)


def test_score_range_miss_and_gap_wrong() -> None:
    result = score_forecast(
        direction={"up": 0.2, "flat": 0.6, "down": 0.2},
        gap={"up": 0.2, "flat": 0.6, "down": 0.2},
        range_low=24900.0,
        range_high=25100.0,
        reference_close=25000.0,
        actual_open=24850.0,  # -0.6% gap -> down, argmax was flat
        actual_high=25020.0,
        actual_low=24700.0,  # below band
        actual_close=24800.0,
    )
    assert result["range_hit"] is False
    assert result["gap_correct"] is False


# ------------------------------------------------------------------ training


def test_training_gate_and_walk_forward_no_lookahead() -> None:
    assert training_readiness(0)["status"] == "INSUFFICIENT_HISTORY"
    assert training_readiness(59)["calibrated"] is False
    assert training_readiness(60)["calibrated"] is True
    assert training_readiness(119)["status"] == "INSUFFICIENT_HISTORY"
    assert training_readiness(120)["status"] == "READY"

    splits = walk_forward_splits(140, min_train=80, step=20)
    assert splits
    for train_idx, test_idx in splits:
        assert max(train_idx) < min(test_idx)

    rows = [({"up": 0.5, "flat": 0.3, "down": 0.2}, "up")] * 30
    gated = fit_temperature_calibration(rows, scored_sessions=30)
    assert gated["status"] == "INSUFFICIENT_HISTORY"
    assert gated["temperature"] is None

    rows = [({"up": 0.5, "flat": 0.3, "down": 0.2}, "up")] * 140
    fitted = fit_temperature_calibration(rows, scored_sessions=140)
    assert fitted["status"] == "READY"
    assert fitted["brier_calibrated"] is not None
    assert fitted["brier_calibrated"] <= fitted["brier_raw"] + 1e-9
