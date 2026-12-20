"""Unit tests for the AI Trade Review Coach deterministic layer + grounding."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from app.ai.nim.client import NIMCompletionResult
from app.core.exceptions import NotFoundError
from app.journal.coach import (
    compute_entry_deviation_pct,
    compute_r_multiple,
    derive_tags,
    deterministic_next_action,
    evaluate_rules,
    generate_trade_review,
    tags_known,
)
from app.models.paper import PaperAccount, PaperOrder, PaperPosition
from app.models.trading import TradeJournal
from app.models.user import User

D = Decimal


def clean_facts(**overrides: Any) -> dict[str, Any]:
    """A fully-judged, plan-adherent single-leg BUY trade."""
    facts: dict[str, Any] = {
        "execution_mode": "PAPER",
        "strategy_code": "LONG_CALL_MOMENTUM",
        "market_regime": "BULLISH_TREND",
        "side": "BUY",
        "entry_price": D("100.00"),
        "exit_price": D("130.00"),
        "quantity": 50,
        "planned_entry": D("100.00"),
        "planned_stop": D("90.00"),
        "planned_target": D("130.00"),
        "planned_risk_inr": D("500.00"),
        "planned_risk_source": "proposal",
        "planned_rr": D("3.0"),
        "actual_risk_inr": D("500.00"),
        "max_holding_minutes": 120,
        "hold_minutes": D("60"),
        "entry_deviation_pct": D("0"),
        "exit_reason": "TARGET_HIT",
        "mfe_r": D("3.0"),
        "net_pnl_inr": D("1460.00"),
        "charges_inr": D("40.00"),
        "slippage_vs_mid_inr": D("10.00"),
        "slippage_inr": D("0.00"),
        "cost_total_inr": D("50.00"),
        "r_multiple": D("2.92"),
        "eligible_regimes": ["BULLISH_TREND"],
    }
    facts.update(overrides)
    return facts


def rule_status(results: list[dict[str, Any]], rule: str) -> str:
    return next(r["status"] for r in results if r["rule"] == rule)


# --------------------------------------------------------------- pure helpers


def test_entry_deviation_sign_buy_and_sell() -> None:
    # BUY filled above plan is adverse (+); below plan is favourable (−).
    assert compute_entry_deviation_pct(D("102"), D("100"), "BUY") == D("2.0000")
    assert compute_entry_deviation_pct(D("98"), D("100"), "BUY") == D("-2.0000")
    # SELL filled below plan is adverse (+); above plan is favourable (−).
    assert compute_entry_deviation_pct(D("98"), D("100"), "SELL") == D("2.0000")
    assert compute_entry_deviation_pct(D("102"), D("100"), "SELL") == D("-2.0000")
    assert compute_entry_deviation_pct(None, D("100"), "BUY") is None
    assert compute_entry_deviation_pct(D("100"), None, "BUY") is None
    assert compute_entry_deviation_pct(D("100"), D("100"), "MULTI") is None


def test_r_multiple_computation() -> None:
    assert compute_r_multiple(D("1000"), D("500")) == D("2.0000")
    assert compute_r_multiple(D("-640"), D("500")) == D("-1.2800")
    assert compute_r_multiple(D("100"), None) is None
    assert compute_r_multiple(D("100"), D("0")) is None
    assert compute_r_multiple(None, D("500")) is None


# --------------------------------------------------------------------- rules


def test_clean_trade_passes_everything_and_tags_none() -> None:
    results = evaluate_rules(clean_facts())
    assert {r["status"] for r in results} == {"PASS"}
    assert derive_tags(results, clean_facts()) == ["NONE"]
    assert tags_known(results) is True
    assert "Repeat this process" in deterministic_next_action(["NONE"], clean_facts())


def test_chased_entry_fail_and_favourable_fill_passes() -> None:
    chased = clean_facts(entry_price=D("102"), entry_deviation_pct=D("2.0"))
    results = evaluate_rules(chased)
    assert rule_status(results, "ENTRY_WITHIN_PLAN") == "FAIL"
    assert derive_tags(results, chased) == ["CHASED_ENTRY"]
    assert "Cap entry deviation" in deterministic_next_action(["CHASED_ENTRY"], chased)

    favourable = clean_facts(entry_price=D("97"), entry_deviation_pct=D("-3.0"))
    results = evaluate_rules(favourable)
    assert rule_status(results, "ENTRY_WITHIN_PLAN") == "PASS"

    unknown = evaluate_rules(clean_facts(planned_entry=None, entry_deviation_pct=None))
    assert rule_status(unknown, "ENTRY_WITHIN_PLAN") == "UNKNOWN"


def test_oversized_fail_and_derived_plan_unknown() -> None:
    oversized = clean_facts(actual_risk_inr=D("600.00"))
    results = evaluate_rules(oversized)
    assert rule_status(results, "SIZE_WITHIN_PLAN") == "FAIL"
    assert "OVERSIZED" in derive_tags(results, oversized)
    assert "Cut size to plan" in deterministic_next_action(["OVERSIZED"], oversized)

    derived = clean_facts(planned_risk_source="derived_from_initial_stop")
    assert rule_status(evaluate_rules(derived), "SIZE_WITHIN_PLAN") == "UNKNOWN"

    missing = clean_facts(actual_risk_inr=None)
    assert rule_status(evaluate_rules(missing), "SIZE_WITHIN_PLAN") == "UNKNOWN"


def test_stop_respected_thresholds_and_exit_reason() -> None:
    blown = clean_facts(
        exit_price=D("80"), exit_reason="MANUAL_EXIT", net_pnl_inr=D("-1040"), r_multiple=D("-2.08"), mfe_r=D("0.2")
    )
    results = evaluate_rules(blown)
    assert rule_status(results, "STOP_RESPECTED") == "FAIL"
    assert derive_tags(results, blown)[0] == "STOP_NOT_RESPECTED"
    assert "Respect the stop" in deterministic_next_action(["STOP_NOT_RESPECTED"], blown)

    # Same loss with a recorded stop exit: the stop fired (gap overshoot).
    stopped = clean_facts(
        exit_price=D("80"),
        exit_reason="STOP_LOSS_TRIGGERED",
        net_pnl_inr=D("-1040"),
        r_multiple=D("-2.08"),
        mfe_r=D("0.2"),
    )
    assert rule_status(evaluate_rules(stopped), "STOP_RESPECTED") == "PASS"

    # Middle band (1.15×–1.30×) without stop exit: PASS with overshoot detail.
    middle = clean_facts(
        exit_price=D("87.6"), exit_reason="MANUAL_EXIT", net_pnl_inr=D("-620"), r_multiple=D("-1.24"), mfe_r=D("0.2")
    )
    middle_result = next(r for r in evaluate_rules(middle) if r["rule"] == "STOP_RESPECTED")
    assert middle_result["status"] == "PASS"
    assert "overshoot" in middle_result["detail"]

    unknown = clean_facts(planned_risk_inr=None)
    assert rule_status(evaluate_rules(unknown), "STOP_RESPECTED") == "UNKNOWN"


def test_early_exit_fail_and_unknown_paths() -> None:
    early = clean_facts(
        exit_price=D("110"), exit_reason="MANUAL_EXIT", mfe_r=D("2.8"), net_pnl_inr=D("460"), r_multiple=D("0.92")
    )
    results = evaluate_rules(early)
    assert rule_status(results, "TARGET_DISCIPLINE") == "FAIL"
    assert "EARLY_EXIT" in derive_tags(results, early)
    assert "Let winners run" in deterministic_next_action(["EARLY_EXIT"], early)

    # Trailing-stop exit after a big favourable move is disciplined, not early.
    trailed = clean_facts(
        exit_price=D("110"),
        exit_reason="TRAILING_STOP_EXIT",
        mfe_r=D("2.8"),
        net_pnl_inr=D("460"),
        r_multiple=D("0.92"),
    )
    assert rule_status(evaluate_rules(trailed), "TARGET_DISCIPLINE") == "PASS"

    basket = clean_facts(mfe_r=None)
    assert rule_status(evaluate_rules(basket), "TARGET_DISCIPLINE") == "UNKNOWN"


def test_time_stop_and_regime_and_cost_rules() -> None:
    held = clean_facts(hold_minutes=D("200"), exit_reason="MANUAL_EXIT")
    results = evaluate_rules(held)
    assert rule_status(results, "TIME_STOP_RESPECTED") == "FAIL"
    assert "HELD_PAST_TIME_STOP" in derive_tags(results, held)

    flattened = clean_facts(hold_minutes=D("200"), exit_reason="TIME_FLATTEN")
    assert rule_status(evaluate_rules(flattened), "TIME_STOP_RESPECTED") == "PASS"

    wrong_regime = clean_facts(market_regime="SIDEWAYS_RANGE")
    results = evaluate_rules(wrong_regime)
    assert rule_status(results, "REGIME_ALIGNMENT") == "FAIL"
    assert "TRADED_AGAINST_REGIME" in derive_tags(results, wrong_regime)

    unjudgeable = clean_facts(market_regime="LIVE_SESSION")
    assert rule_status(evaluate_rules(unjudgeable), "REGIME_ALIGNMENT") == "UNKNOWN"
    no_catalog = clean_facts(eligible_regimes=None)
    assert rule_status(evaluate_rules(no_catalog), "REGIME_ALIGNMENT") == "UNKNOWN"

    costly = clean_facts(charges_inr=D("150"), slippage_vs_mid_inr=D("40"), cost_total_inr=D("190"))
    results = evaluate_rules(costly)
    assert rule_status(results, "COST_DRAG") == "FAIL"
    assert "COST_DRAG_HIGH" in derive_tags(results, costly)


def test_unknowns_without_failures_yield_empty_tags() -> None:
    sparse = clean_facts(
        planned_entry=None,
        entry_deviation_pct=None,
        actual_risk_inr=None,
        planned_risk_source="derived_from_initial_stop",
        mfe_r=None,
        max_holding_minutes=None,
        eligible_regimes=None,
    )
    results = evaluate_rules(sparse)
    assert not any(r["status"] == "FAIL" for r in results)
    assert derive_tags(results, sparse) == []
    assert tags_known(results) is False
    assert "Not enough recorded plan data" in deterministic_next_action([], sparse)


def test_tag_severity_order_drives_next_action() -> None:
    messy = clean_facts(
        entry_price=D("103"),
        entry_deviation_pct=D("3.0"),
        actual_risk_inr=D("700"),
        exit_price=D("75"),
        exit_reason="MANUAL_EXIT",
        net_pnl_inr=D("-1290"),
        r_multiple=D("-2.58"),
        mfe_r=D("0.1"),
        hold_minutes=D("300"),
        market_regime="BEARISH_TREND",
        cost_total_inr=D("200"),
    )
    results = evaluate_rules(messy)
    tags = derive_tags(results, messy)
    assert tags[0] == "STOP_NOT_RESPECTED"
    assert tags[1] == "OVERSIZED"
    assert "Respect the stop" in deterministic_next_action(tags, messy)


# ------------------------------------------------- NIM grounding (fake client)


class FakeNIMClient:
    def __init__(self, parsed: dict[str, Any]) -> None:
        self._parsed = parsed

    async def chat_completion(self, **_kwargs: Any) -> NIMCompletionResult:
        return NIMCompletionResult(
            content="{}",
            parsed_json=self._parsed,
            model_id="fake/coach-model",
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
            estimated_cost_usd=D("0.0001"),
            latency_ms=5,
            is_mock=True,
        )


async def _seed_paper_trade(db_session) -> tuple[User, TradeJournal]:  # type: ignore[no-untyped-def]
    user = User(
        email="coach@example.in",
        username="coach_user",
        full_name="Coach User",
        password_hash="unused-in-unit-tests",
    )
    db_session.add(user)
    await db_session.flush()
    account = PaperAccount(user_id=user.id)
    db_session.add(account)
    await db_session.flush()
    opened = datetime(2026, 12, 18, 4, 0, tzinfo=UTC)
    closed = opened + timedelta(minutes=60)
    basket_id = uuid.uuid4()
    position = PaperPosition(
        paper_account_id=account.id,
        basket_id=basket_id,
        underlying_name="NIFTY",
        strategy_code="LONG_CALL_MOMENTUM",
        trading_symbol="NIFTY26DEC26000CE",
        symbol_token="12345",
        side="BUY",
        quantity=50,
        initial_quantity=50,
        average_entry_price=D("100.00"),
        current_price=D("130.00"),
        initial_stop_loss_price=D("90.00"),
        stop_loss_price=D("90.00"),
        target_price=D("130.00"),
        highest_favorable_price=D("130.00"),
        status="CLOSED",
        exit_reason="TARGET_HIT",
        opened_at=opened,
        closed_at=closed,
    )
    db_session.add(position)
    journal = TradeJournal(
        user_id=user.id,
        execution_mode="PAPER",
        underlying_name="NIFTY",
        trading_symbol="NIFTY26DEC26000CE",
        strategy_code="LONG_CALL_MOMENTUM",
        market_regime="BULLISH_TREND",
        outcome_status="WIN",
        net_pnl_inr=D("1460.00"),
        charges_inr=D("40.00"),
        slippage_inr=D("0.00"),
        entry_ts=opened,
        exit_ts=closed,
        decision_snapshot={"basket_id": str(basket_id), "side": "BUY"},
        notes="TARGET_HIT",
    )
    db_session.add(journal)
    await db_session.commit()
    return user, journal


async def test_grounded_nim_narrative_completes(db_session) -> None:  # type: ignore[no-untyped-def]
    user, journal = await _seed_paper_trade(db_session)
    fake = FakeNIMClient(
        {
            "summary": "The trade exited at its target for a net gain of 1460 after 40 in charges.",
            "observations": ["Holding time stayed within the plan."],
            "next_action": "Keep the same entry and exit process for the next trade.",
        }
    )
    review = await generate_trade_review(db_session, user_id=user.id, journal_id=journal.id, nim_client=fake)
    assert review["status"] == "COMPLETED"
    assert review["grounding_status"] == "GROUNDED"
    assert review["narrative"] is not None and "1460" in review["narrative"]
    assert review["next_action"].startswith("Keep the same entry")
    assert review["model_id"] == "fake/coach-model"


async def test_ungrounded_nim_narrative_is_suppressed(db_session) -> None:  # type: ignore[no-untyped-def]
    user, journal = await _seed_paper_trade(db_session)
    fake = FakeNIMClient(
        {
            "summary": "The trade lost 99999 rupees after a huge adverse move.",
            "observations": ["Slippage alone cost 8888."],
            "next_action": "Reduce size by 7777 next time.",
        }
    )
    review = await generate_trade_review(db_session, user_id=user.id, journal_id=journal.id, nim_client=fake)
    assert review["status"] == "DEGRADED"
    assert review["narrative"] is None
    assert review["grounding_status"] in ("PARTIAL", "UNGROUNDED")
    # Deterministic next action survives; fabricated prose does not.
    assert review["next_action"]
    assert "99999" not in (review["next_action"] or "")
    assert review["metrics"]["grounding"]["ungrounded_numbers"]


async def test_deterministic_review_without_narrative_and_cache(db_session) -> None:  # type: ignore[no-untyped-def]
    user, journal = await _seed_paper_trade(db_session)
    review = await generate_trade_review(db_session, user_id=user.id, journal_id=journal.id, with_narrative=False)
    assert review["status"] == "DEGRADED"
    assert review["narrative"] is None
    assert review["metrics"]["facts"]["r_multiple"] == "2.9200"
    assert any("MAE" in gap for gap in review["metrics"]["data_gaps"])

    cached = await generate_trade_review(db_session, user_id=user.id, journal_id=journal.id, with_narrative=False)
    assert cached["cached"] is True
    assert cached["id"] == review["id"]


async def test_integer_percent_citation_grounds_via_derived_fraction(db_session) -> None:  # type: ignore[no-untyped-def]
    """A "2%" deviation citation must ground even though 2 is a small
    integer excluded from the grounding allowed-set (0.02 × 100 matches)."""
    user, journal = await _seed_paper_trade(db_session)
    account = await db_session.scalar(select(PaperAccount).where(PaperAccount.user_id == user.id))
    position = await db_session.scalar(select(PaperPosition).where(PaperPosition.paper_account_id == account.id))
    position.average_entry_price = D("102.00")
    position.current_price = D("90.00")
    position.exit_reason = "STOP_LOSS_TRIGGERED"
    journal.net_pnl_inr = D("-640.00")
    journal.outcome_status = "LOSS"
    journal.notes = "STOP_LOSS_TRIGGERED"
    db_session.add(
        PaperOrder(
            paper_account_id=account.id,
            basket_id=position.basket_id,
            trading_symbol=position.trading_symbol,
            symbol_token="12345",
            side="BUY",
            order_type="LIMIT",
            quantity=50,
            filled_quantity=50,
            limit_price=D("100.00"),
            status="FILLED",
            created_at=position.opened_at,
        )
    )
    await db_session.commit()

    fake = FakeNIMClient(
        {
            "summary": "The fill was 2% worse than the planned entry and the trade lost 640.",
            "observations": ["The stop exit fired as planned."],
            "next_action": "Use a limit order at the planned price next time.",
        }
    )
    review = await generate_trade_review(db_session, user_id=user.id, journal_id=journal.id, nim_client=fake)
    assert review["status"] == "COMPLETED"
    assert review["grounding_status"] == "GROUNDED"
    assert "CHASED_ENTRY" in review["tags"]


async def test_review_for_other_users_journal_is_not_found(db_session) -> None:  # type: ignore[no-untyped-def]
    _user, journal = await _seed_paper_trade(db_session)
    with pytest.raises(NotFoundError):
        await generate_trade_review(db_session, user_id=uuid.uuid4(), journal_id=journal.id, with_narrative=False)
