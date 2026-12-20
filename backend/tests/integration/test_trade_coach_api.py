"""Integration tests for the Trade Review Coach journal API (Tool 2).

NIM is unconfigured in tests (NVIDIA_API_KEY=""), so generated reviews take
the deterministic DEGRADED path — exactly what these tests assert.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from httpx import AsyncClient

from app.models.paper import PaperAccount, PaperExecution, PaperOrder, PaperPosition
from app.models.strategy import StrategyTemplate, StrategyVersion
from app.models.trading import TradeJournal, TradeProposal
from app.models.user import User

D = Decimal


async def _bootstrap_headers(client: AsyncClient) -> dict[str, str]:
    boot = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "coach-admin@aioptions.in",
            "username": "coach_admin",
            "full_name": "Coach Admin",
            "password": "CoachStrongPassword#2026",
        },
    )
    assert boot.status_code == 201
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "coach_admin", "password": "CoachStrongPassword#2026"},
    )
    assert login.status_code == 200
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _seed_chased_oversized_trade(factory, user_id: uuid.UUID) -> uuid.UUID:  # type: ignore[no-untyped-def]
    """Paper trade: planned entry 100/stop 90/qty 50 (risk ₹500), filled at
    102 (chased + oversized), stopped out at 90 for −₹640 net (−1.28R)."""
    opened = datetime.now(UTC) - timedelta(days=1)
    closed = opened + timedelta(minutes=60)
    basket_id = uuid.uuid4()
    async with factory() as db:
        template = StrategyTemplate(
            strategy_code="LONG_CALL_MOMENTUM",
            name="Long Call Momentum",
            category="BUYING",
            trading_style="INTRADAY",
            description="test template",
        )
        db.add(template)
        await db.flush()
        version = StrategyVersion(
            template_id=template.id,
            version="v1",
            eligible_regimes=["BULLISH_TREND"],
            max_holding_minutes=120,
        )
        db.add(version)
        await db.flush()
        proposal = TradeProposal(
            user_id=user_id,
            strategy_version_id=version.id,
            execution_mode="PAPER",
            underlying_name="NIFTY",
            trading_symbol="NIFTY26DEC26000CE",
            expiry_date=opened.date(),
            strike_price=D("26000"),
            option_type="CE",
            side="BUY",
            quantity=50,
            proposed_entry_price=D("100.00"),
            stop_loss_price=D("90.00"),
            target_price=D("130.00"),
            max_loss_inr=D("500.00"),
            estimated_margin_inr=D("5000.00"),
            reward_to_risk=D("3.0"),
            data_timestamp=opened,
            expires_at=closed,
            binding_hash="coach-test-hash",
        )
        db.add(proposal)
        # Bootstrap may already have created the user's paper account.
        from sqlalchemy import select

        account = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
        if account is None:
            account = PaperAccount(user_id=user_id)
            db.add(account)
            await db.flush()
        order = PaperOrder(
            paper_account_id=account.id,
            proposal_id=proposal.id,
            basket_id=basket_id,
            trading_symbol="NIFTY26DEC26000CE",
            symbol_token="12345",
            side="BUY",
            order_type="LIMIT",
            quantity=50,
            filled_quantity=50,
            limit_price=D("100.00"),
            average_fill_price=D("102.00"),
            status="FILLED",
            created_at=opened - timedelta(seconds=30),
        )
        db.add(order)
        await db.flush()
        db.add(
            PaperExecution(
                paper_order_id=order.id,
                trading_symbol="NIFTY26DEC26000CE",
                side="BUY",
                quantity=50,
                fill_price=D("102.00"),
                slippage_points=D("0.10"),
                charges_inr=D("20.00"),
                executed_at=opened,
            )
        )
        db.add(
            PaperPosition(
                paper_account_id=account.id,
                basket_id=basket_id,
                underlying_name="NIFTY",
                strategy_code="LONG_CALL_MOMENTUM",
                trading_symbol="NIFTY26DEC26000CE",
                symbol_token="12345",
                side="BUY",
                quantity=50,
                initial_quantity=50,
                average_entry_price=D("102.00"),
                current_price=D("90.00"),
                initial_stop_loss_price=D("90.00"),
                stop_loss_price=D("90.00"),
                target_price=D("130.00"),
                highest_favorable_price=D("110.00"),
                realized_pnl_inr=D("-640.00"),
                status="CLOSED",
                exit_reason="STOP_LOSS_TRIGGERED",
                opened_at=opened,
                closed_at=closed,
            )
        )
        journal = TradeJournal(
            user_id=user_id,
            execution_mode="PAPER",
            underlying_name="NIFTY",
            trading_symbol="NIFTY26DEC26000CE",
            strategy_code="LONG_CALL_MOMENTUM",
            market_regime="BULLISH_TREND",
            outcome_status="LOSS",
            net_pnl_inr=D("-640.00"),
            charges_inr=D("40.00"),
            slippage_inr=D("0.00"),
            entry_ts=opened,
            exit_ts=closed,
            decision_snapshot={"basket_id": str(basket_id), "side": "BUY"},
            notes="STOP_LOSS_TRIGGERED",
        )
        db.add(journal)
        await db.commit()
        return journal.id


async def test_trade_coach_review_flow(client: AsyncClient, test_session_factory) -> None:  # type: ignore[no-untyped-def]
    headers = await _bootstrap_headers(client)
    me = await client.get("/api/v1/auth/me", headers=headers)
    user_id = uuid.UUID(me.json()["id"])
    journal_id = await _seed_chased_oversized_trade(test_session_factory, user_id)

    # No review yet.
    before = await client.get(f"/api/v1/journal/{journal_id}/review", headers=headers)
    assert before.status_code == 200
    assert before.json() == {"review": None}

    # Detail assembles facts without generating a review.
    detail = await client.get(f"/api/v1/journal/{journal_id}", headers=headers)
    assert detail.status_code == 200
    facts = detail.json()["facts"]
    assert float(facts["entry_price"]) == 102.0
    assert float(facts["planned_entry"]) == 100.0
    assert facts["planned_risk_inr"] == "500.00"
    assert facts["r_multiple"] == "-1.2800"
    assert facts["match_quality"] == "EXACT_BASKET"
    assert any("MAE" in gap for gap in detail.json()["data_gaps"])

    # Generate: NIM unconfigured in tests → deterministic DEGRADED review.
    created = await client.post(f"/api/v1/journal/{journal_id}/review", headers=headers)
    assert created.status_code == 200
    review = created.json()
    assert review["status"] == "DEGRADED"
    assert review["narrative"] is None
    assert review["tags"] == ["OVERSIZED", "CHASED_ENTRY"]
    assert review["tags_known"] is True
    assert "Cut size to plan" in review["next_action"]
    rules = {r["rule"]: r["status"] for r in review["metrics"]["rules"]}
    assert rules == {
        "ENTRY_WITHIN_PLAN": "FAIL",
        "SIZE_WITHIN_PLAN": "FAIL",
        "STOP_RESPECTED": "PASS",
        "TARGET_DISCIPLINE": "PASS",
        "TIME_STOP_RESPECTED": "PASS",
        "REGIME_ALIGNMENT": "PASS",
        "COST_DRAG": "PASS",
    }
    assert review["metrics"]["facts"]["entry_deviation_pct"] == "2.0000"
    assert review["metrics"]["facts"]["slippage_vs_mid_inr"] == "5.00"
    assert review["metrics"]["facts"]["slippage_approx"] is True

    # Cached review is returned without regeneration.
    cached = await client.get(f"/api/v1/journal/{journal_id}/review", headers=headers)
    assert cached.status_code == 200
    assert cached.json()["review"]["id"] == review["id"]
    assert cached.json()["review"]["cached"] is True

    # Regenerate updates in place.
    regenerated = await client.post(f"/api/v1/journal/{journal_id}/review?regenerate=true", headers=headers)
    assert regenerated.status_code == 200
    assert regenerated.json()["id"] == review["id"]
    assert regenerated.json()["cached"] is False

    # Weekly report aggregates the deterministic review.
    weekly = await client.get("/api/v1/journal/coach/weekly?days=28", headers=headers)
    assert weekly.status_code == 200
    report = weekly.json()
    assert report["headline"]["trades_reviewed"] == 1
    assert report["headline"]["net_pnl_inr"] == "-640.00"
    assert report["headline"]["total_r"] == "-1.2800"
    habits = {h["tag"]: h for h in report["costliest_habits"]}
    assert habits["CHASED_ENTRY"]["avoidable_cost_inr"] == "640.00"
    assert habits["OVERSIZED"]["trades"] == 1
    setups = {s["strategy_code"]: s for s in report["per_setup"]}
    assert setups["LONG_CALL_MOMENTUM"]["n"] == 1
    assert setups["LONG_CALL_MOMENTUM"]["win_rate"] == 0.0
    assert setups["LONG_CALL_MOMENTUM"]["avg_r"] == "-1.2800"
    assert report["adherence_trend"][0]["pass_rate"] == round(5 / 7, 4)


async def test_trade_coach_other_user_journal_is_404(client: AsyncClient, test_session_factory) -> None:  # type: ignore[no-untyped-def]
    headers = await _bootstrap_headers(client)
    async with test_session_factory() as db:
        other = User(
            email="other@example.in",
            username="other_user",
            full_name="Other User",
            password_hash="unused",
        )
        db.add(other)
        await db.flush()
        journal = TradeJournal(
            user_id=other.id,
            execution_mode="PAPER",
            underlying_name="NIFTY",
            trading_symbol="NIFTY26DEC26000CE",
            strategy_code="LONG_CALL_MOMENTUM",
            market_regime="BULLISH_TREND",
            outcome_status="LOSS",
            net_pnl_inr=D("-100.00"),
        )
        db.add(journal)
        await db.commit()
        other_journal_id = journal.id

    for method, path in (
        ("GET", f"/api/v1/journal/{other_journal_id}"),
        ("GET", f"/api/v1/journal/{other_journal_id}/review"),
        ("POST", f"/api/v1/journal/{other_journal_id}/review"),
    ):
        res = await client.request(method, path, headers=headers)
        assert res.status_code == 404, (method, path, res.text)

    missing = await client.get(f"/api/v1/journal/{uuid.uuid4()}", headers=headers)
    assert missing.status_code == 404


async def test_weekly_coach_empty_state(client: AsyncClient) -> None:
    headers = await _bootstrap_headers(client)
    weekly = await client.get("/api/v1/journal/coach/weekly", headers=headers)
    assert weekly.status_code == 200
    report = weekly.json()
    assert report["headline"]["trades_reviewed"] == 0
    assert report["headline"]["overall_pass_rate"] is None
    assert report["costliest_habits"] == []
    assert report["per_setup"] == []
    assert report["adherence_trend"] == []
