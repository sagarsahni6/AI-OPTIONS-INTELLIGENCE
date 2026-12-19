from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.shadow.service import (
    calibration_dataset,
    decision_for_record,
    expectancy_by_strategy_regime,
    mark_executed,
    record_candidate_dict,
    record_generated_candidates,
    settle_due_candidates,
    shadow_summary,
    veto_precision,
)
from app.shadow.settlement import settle_candidate

ENTRY = datetime(2026, 10, 26, 4, 0, tzinfo=UTC)  # 09:30 IST
EXPIRY = date(2026, 10, 29)


def _legs() -> list[dict]:
    return [
        {
            "trading_symbol": "NIFTY29OCT2624450PE",
            "option_type": "PE",
            "side": "SELL",
            "strike_price": "24450",
            "expiry_date": EXPIRY.isoformat(),
            "lot_size": 65,
            "lots": 1,
            "entry_price": "20.00",
        },
        {
            "trading_symbol": "NIFTY29OCT2624350PE",
            "option_type": "PE",
            "side": "BUY",
            "strike_price": "24350",
            "expiry_date": EXPIRY.isoformat(),
            "lot_size": 65,
            "lots": 1,
            "entry_price": "8.00",
        },
    ]


def _record(ref: str, *, status: str = "CANDIDATE", feasible: bool = True, vetoes: list | None = None) -> dict:
    return {
        "candidate_id": ref,
        "strategy_code": "BULL_PUT_SPREAD",
        "underlying_name": "NIFTY",
        "direction": "BULLISH",
        "quality_score": "72.50",
        "status": status,
        "capital_feasible": feasible,
        "suggested_lots": 1 if feasible else 0,
        "max_loss_per_lot_inr": "5720.00",
        "max_profit_per_lot_inr": "780.00",
        "expected_value_inr": "420.00",
        "prob_of_profit_pct": "74.00",
        "reward_to_risk": "0.14",
        "stop_loss_price": "24.00",
        "target_price": "5.40",
        "holding_mode": "INTRADAY",
        "legs": _legs(),
        "veto_reasons": vetoes or [],
        "score_breakdown": {"min_leg_liquidity_score": 80.0},
    }


def _snap(ts: datetime, spot: str, short: tuple[str, str], long: tuple[str, str]) -> dict:
    return {
        "ts": ts,
        "spot": Decimal(spot),
        "marks": {
            "NIFTY29OCT2624450PE": (Decimal(short[0]), Decimal(short[1])),
            "NIFTY29OCT2624350PE": (Decimal(long[0]), Decimal(long[1])),
        },
    }


def test_decision_mapping() -> None:
    assert decision_for_record(_record("a")) == "TAKEN"
    assert decision_for_record(_record("b", feasible=False)) == "CAPITAL_INFEASIBLE"
    assert decision_for_record(_record("c", status="WAIT", vetoes=["NEGATIVE_EXPECTED_VALUE"])) == "VETOED"
    assert decision_for_record(_record("d", status="WAIT")) == "WAIT"
    assert decision_for_record(_record("e", status="WAIT", feasible=False)) == "CAPITAL_INFEASIBLE"


def test_settlement_credit_50pct_target() -> None:
    # Net credit 12/share; marks decay basket to ~6/share -> 50% credit TP.
    path = [_snap(ENTRY + timedelta(minutes=30), "24600", ("6.80", "7.20"), ("2.30", "2.70"))]
    result = settle_candidate(
        legs=_legs(),
        entry_ts=ENTRY,
        price_path=path,
        strategy_code="BULL_PUT_SPREAD",
        max_loss_per_lot_inr=Decimal("5720"),
        suggested_lots=1,
    )
    assert result is not None
    assert result.exit_reason == "CREDIT_50PCT_PROFIT_EXIT"
    assert result.net_pnl_inr > Decimal("0")
    assert result.r_multiple is not None and result.r_multiple > Decimal("0")
    assert result.charges_inr > Decimal("0")


def test_settlement_strike_touch_exit() -> None:
    # Spot falls through the 24450 short put strike.
    path = [_snap(ENTRY + timedelta(minutes=30), "24400", ("38.00", "40.00"), ("18.00", "20.00"))]
    result = settle_candidate(
        legs=_legs(),
        entry_ts=ENTRY,
        price_path=path,
        strategy_code="BULL_PUT_SPREAD",
        max_loss_per_lot_inr=Decimal("5720"),
        suggested_lots=1,
    )
    assert result is not None
    assert result.exit_reason in {"SHORT_STRIKE_TOUCH_EXIT", "2X_CREDIT_LOSS_EXIT", "SHORT_LEG_DELTA_BREACH_EXIT"}
    assert result.net_pnl_inr < Decimal("0")
    assert result.r_multiple is not None and result.r_multiple < Decimal("0")


def test_settlement_expiry_intrinsic() -> None:
    expiry_ts = datetime(2026, 10, 29, 10, 5, tzinfo=UTC)  # 15:35 IST on expiry
    path = [_snap(expiry_ts, "24600", ("0.05", "0.10"), ("0.05", "0.10"))]
    result = settle_candidate(
        legs=_legs(),
        entry_ts=ENTRY,
        price_path=path,
        strategy_code="BULL_PUT_SPREAD",
        holding_mode="SWING",
        max_loss_per_lot_inr=Decimal("5720"),
        suggested_lots=1,
    )
    assert result is not None
    assert result.exit_reason == "EXPIRY_SETTLEMENT"
    # Both puts expire worthless at spot 24600: keep full credit minus entry charges.
    assert result.net_pnl_inr > Decimal("600")


def test_settlement_stays_open_without_trigger() -> None:
    path = [_snap(ENTRY + timedelta(minutes=30), "24600", ("19.00", "20.00"), ("7.00", "8.00"))]
    result = settle_candidate(
        legs=_legs(),
        entry_ts=ENTRY,
        price_path=path,
        strategy_code="BULL_PUT_SPREAD",
        max_loss_per_lot_inr=Decimal("5720"),
        suggested_lots=1,
    )
    assert result is None


async def test_record_settle_and_queries(db_session) -> None:
    taken = await record_candidate_dict(db_session, _record("taken-1"), source="PAPER", entry_ts=ENTRY)
    vetoed = await record_candidate_dict(
        db_session,
        _record("vetoed-1", status="WAIT", vetoes=["NEGATIVE_EXPECTED_VALUE"]),
        source="PAPER",
        entry_ts=ENTRY,
    )
    infeasible = await record_candidate_dict(
        db_session, _record("infeas-1", feasible=False), source="PAPER", entry_ts=ENTRY
    )
    assert taken is not None and taken.decision == "TAKEN"
    assert vetoed is not None and vetoed.decision == "VETOED"
    assert infeasible is not None and infeasible.decision == "CAPITAL_INFEASIBLE"
    assert taken.features["weighted_score"] == 72.5
    assert taken.features["ev_ratio"] is not None

    marked = await mark_executed(db_session, ["taken-1"])
    assert marked == 1
    await db_session.commit()

    # Duplicate recording is a no-op (same candidate_ref + source).
    dup = await record_candidate_dict(db_session, _record("taken-1"), source="PAPER", entry_ts=ENTRY)
    assert dup is not None and dup.id == taken.id

    counts = await settle_due_candidates(
        db_session,
        marks_by_symbol={
            "NIFTY29OCT2624450PE": (Decimal("6.80"), Decimal("7.20")),
            "NIFTY29OCT2624350PE": (Decimal("2.30"), Decimal("2.70")),
        },
        spot_by_underlying={"NIFTY": Decimal("24600")},
        now_utc=ENTRY + timedelta(minutes=45),
    )
    await db_session.commit()
    assert counts["settled"] == 3

    by_sr = await expectancy_by_strategy_regime(db_session)
    assert len(by_sr) == 1
    assert by_sr[0]["n_settled"] == 3
    assert by_sr[0]["expectancy_r"] > 0

    vp = await veto_precision(db_session)
    assert vp["vetoed_n"] == 1
    assert vp["veto_precision"] == 0.0  # vetoed candidate would have won
    assert vp["veto_value_r"] < 0

    dataset = await calibration_dataset(db_session)
    assert len(dataset) == 3
    assert all(r["label"] == 1 for r in dataset)

    summary = await shadow_summary(db_session)
    assert summary["total_candidates"] == 3
    assert summary["by_status"]["SETTLED"] == 3
    assert summary["calibration"]["settled_outcomes"] == 3
    assert summary["calibration"]["active"] is False


async def test_record_generated_never_raises_on_bad_input(db_session) -> None:
    recorded = await record_generated_candidates(
        db_session,
        {"candidates": [{"candidate_id": "bad-1"}, None, {"strategy_code": "X"}], "market_regime": "SIDEWAYS_RANGE"},
        source="PAPER",
    )
    assert recorded >= 1  # malformed entries are skipped or defaulted, never raised
    await db_session.commit()
    summary = await shadow_summary(db_session)
    assert summary["total_candidates"] >= 1
