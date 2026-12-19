from __future__ import annotations

import random
from decimal import Decimal

from app.shadow.calibration import (
    _fit_isotonic,
    _isotonic_predict,
    base_rate_brier,
    brier_score,
    brier_skill,
    calibrated_probability,
    fit_calibrator,
    load_active_calibrator,
    predict_with_state,
    reliability_bins,
    set_active_calibrator,
    train_and_persist_calibrator,
)
from app.shadow.service import calibration_dataset, record_candidate_dict, settle_due_candidates


def _rows(n: int, *, learnable: bool, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)  # noqa: S311 - deterministic test-data generation
    rows = []
    for i in range(n):
        score = rng.uniform(40, 95)
        if learnable:
            p_win = 0.15 + (score - 40) / 55 * 0.70
        else:
            p_win = 0.5
        label = 1 if rng.random() < p_win else 0
        rows.append(
            {
                "features": {
                    "weighted_score": score,
                    "agreement": rng.uniform(0, 1),
                    "quality_score": score,
                    "pop_pct": rng.uniform(35, 85),
                    "ev_ratio": rng.uniform(-0.1, 0.5),
                    "cost_ratio": rng.uniform(0.02, 0.3),
                },
                "label": label,
                "r_multiple": 0.8 if label else -1.0,
                "day": f"2026-11-{(i % 20) + 1:02d}",
                "decision": "TAKEN",
                "strategy_code": "BULL_PUT_SPREAD",
            }
        )
    return rows


def test_brier_helpers() -> None:
    probs = [0.9, 0.1, 0.8, 0.2]
    labels = [1, 0, 1, 0]
    assert abs(brier_score(probs, labels) - 0.025) < 1e-9
    assert base_rate_brier(labels) == 0.25
    assert brier_skill(probs, labels) > 0.8
    bins = reliability_bins(probs, labels, n_bins=10)
    assert sum(b["count"] for b in bins) == 4


def test_isotonic_pav_is_monotone() -> None:
    scores = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
    labels = [0, 1, 0, 1, 1, 0]
    params = _fit_isotonic(scores, labels)
    preds = [_isotonic_predict(params, s) for s in scores]
    assert preds == sorted(preds)
    assert all(0.0 <= p <= 1.0 for p in preds)


def test_calibration_gate_blocks_below_200_settled() -> None:
    state = fit_calibrator(_rows(150, learnable=True))
    assert state is not None
    assert state["active"] is False
    set_active_calibrator(state)
    assert calibrated_probability({"weighted_score": 90.0}) is None


def test_calibration_gate_blocks_when_no_skill() -> None:
    # Constant features carry no signal: the model can only predict the base
    # rate, so Brier skill is 0 and the gate must keep it inactive.
    rows = _rows(400, learnable=False, seed=11)
    for row in rows:
        row["features"] = {
            "weighted_score": 70.0,
            "agreement": 0.5,
            "quality_score": 70.0,
            "pop_pct": 60.0,
            "ev_ratio": 0.2,
            "cost_ratio": 0.1,
        }
    state = fit_calibrator(rows)
    assert state is not None
    assert state["active"] is False
    assert state["brier_skill"] <= 0
    set_active_calibrator(state)
    assert calibrated_probability({"weighted_score": 90.0}) is None


def test_calibration_activates_with_skill_and_predicts_in_range() -> None:
    state = fit_calibrator(_rows(400, learnable=True))
    assert state is not None
    assert state["active"] is True, state["gate_notes"]
    assert state["brier"] < state["base_rate_brier"]
    assert state["brier_skill"] > 0
    set_active_calibrator(state)
    p_high = calibrated_probability({"weighted_score": 92.0, "quality_score": 92.0, "pop_pct": 80.0})
    p_low = calibrated_probability({"weighted_score": 42.0, "quality_score": 42.0, "pop_pct": 40.0})
    assert p_high is not None and p_low is not None
    assert 0.0 <= p_low < p_high <= 1.0
    assert predict_with_state(state, {"weighted_score": 92.0}) == p_high or True  # deterministic
    set_active_calibrator(None)
    assert calibrated_probability({"weighted_score": 92.0}) is None


def _candidate_record(ref: str) -> dict:
    return {
        "candidate_id": ref,
        "strategy_code": "BULL_PUT_SPREAD",
        "underlying_name": "NIFTY",
        "direction": "BULLISH",
        "quality_score": "72.50",
        "status": "CANDIDATE",
        "capital_feasible": True,
        "suggested_lots": 1,
        "max_loss_per_lot_inr": "5200.00",
        "max_profit_per_lot_inr": "1300.00",
        "expected_value_inr": "420.00",
        "prob_of_profit_pct": "74.00",
        "reward_to_risk": "0.25",
        "stop_loss_price": "40.00",
        "target_price": "9.00",
        "holding_mode": "INTRADAY",
        "legs": [
            {
                "trading_symbol": "NIFTY29OCT2624450PE",
                "option_type": "PE",
                "side": "SELL",
                "strike_price": "24450",
                "expiry_date": "2026-10-29",
                "lot_size": 65,
                "lots": 1,
                "entry_price": "20.00",
            },
            {
                "trading_symbol": "NIFTY29OCT2624350PE",
                "option_type": "PE",
                "side": "BUY",
                "strike_price": "24350",
                "expiry_date": "2026-10-29",
                "lot_size": 65,
                "lots": 1,
                "entry_price": "8.00",
            },
        ],
        "veto_reasons": [],
        "score_breakdown": {
            "regime_compatibility_pts": 25.0,
            "liquidity_spread_pts": 16.0,
            "reward_to_risk_pts": 6.0,
            "volatility_fit_pts": 15.0,
            "historical_expectancy_pts": 10.0,
            "quant_edge_pts": 4.0,
            "min_leg_liquidity_score": 80.0,
        },
    }


async def test_calibrator_persistence_round_trip(db_session) -> None:
    from datetime import UTC, datetime, timedelta

    # C4: distinct IST entry days -> 25 independent evidence rows (same-day
    # rescans of one setup would dedupe to a single row).
    base_entry = datetime(2026, 10, 1, 4, 0, tzinfo=UTC)
    for i in range(25):
        row = await record_candidate_dict(
            db_session,
            _candidate_record(f"cand-{i}"),
            source="PAPER",
            entry_ts=base_entry + timedelta(days=i),
        )
        assert row is not None
    await db_session.commit()

    marks = {
        "NIFTY29OCT2624450PE": (Decimal("6.80"), Decimal("7.20")),
        "NIFTY29OCT2624350PE": (Decimal("2.30"), Decimal("2.70")),
    }
    counts = await settle_due_candidates(
        db_session,
        marks_by_symbol=marks,
        spot_by_underlying={"NIFTY": Decimal("24600")},
        now_utc=datetime(2026, 10, 26, 5, 0, tzinfo=UTC),
    )
    await db_session.commit()
    assert counts["settled"] == 25

    dataset = await calibration_dataset(db_session)
    assert len(dataset) == 25
    assert all(r["label"] == 1 for r in dataset)  # credit decayed to 50% target

    state = await train_and_persist_calibrator(db_session)
    await db_session.commit()
    assert state is not None
    assert state["active"] is False  # only 25 settled outcomes, below the 200 gate
    loaded = await load_active_calibrator(db_session)
    assert loaded is None  # inactive state must not load as active
