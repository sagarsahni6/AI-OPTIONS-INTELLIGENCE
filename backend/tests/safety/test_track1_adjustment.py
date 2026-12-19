"""Track-1 audit fixes: adjustment backtest honesty (H-12), roll-once,
position-sized legs, TWO_X closing basket, flag enforcement (H-11)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.core.exceptions import SafetyViolationError
from app.core.security import hash_password
from app.execution.adjustment_engine import (
    backtest_adjustment_rule,
    scan_adjustment_candidates,
    stage_adjustment_proposal,
)
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument
from app.models.paper import PaperAccount, PaperPosition
from app.models.risk import RiskProfile
from app.models.user import User


async def _seed_user(db):
    user = User(
        email=f"adj-{uuid.uuid4().hex[:6]}@aioptions.in",
        username=f"adj_{uuid.uuid4().hex[:6]}",
        full_name="Adj Test",
        password_hash=hash_password("StrongPass#2026"),
        role="ADMIN",
    )
    db.add(user)
    await db.flush()
    db.add(
        RiskProfile(
            user_id=user.id,
            capital_inr=Decimal("2000000.00"),
            risk_per_trade_pct=Decimal("2.00"),
            max_risk_per_trade_pct=Decimal("2.00"),
            intraday_risk_pct=Decimal("2.00"),
            daily_loss_limit_pct=Decimal("10.00"),
            weekly_loss_limit_pct=Decimal("20.00"),
            max_simultaneous_positions=4,
        )
    )
    await db.commit()
    return user


async def test_backtest_fails_closed_without_recorded_snapshots(db_session):
    user = await _seed_user(db_session)
    broker = MockBrokerAdapter()
    await MarketDataService(broker).sync_instruments(db_session)
    res = await backtest_adjustment_rule(db_session, rule_code="ROLL_TESTED_SIDE", actor_user_id=user.id)
    assert res["backtest_passed"] is False
    assert res["data_source"] == "INSUFFICIENT_RECORDED_SNAPSHOTS"
    assert res["sample_count"] == 0


async def _seed_basket(db, user, broker, *, lots: int = 2):
    mkt = MarketDataService(broker)
    await mkt.sync_instruments(db)
    all_ce = list(
        (
            await db.scalars(
                select(Instrument).where(
                    Instrument.underlying_name == "NIFTY",
                    Instrument.is_active.is_(True),
                    Instrument.option_type == "CE",
                )
            )
        ).all()
    )
    target_exp = sorted({o.expiry_date for o in all_ce if o.expiry_date is not None})[0]
    opts = sorted([o for o in all_ce if o.expiry_date == target_exp], key=lambda x: x.strike_price or Decimal("0"))
    mid = len(opts) // 2
    atm_inst = opts[max(0, mid - 2)]
    wing_inst = opts[min(len(opts) - 1, mid + 3)]
    q = await broker.get_quote(atm_inst.exchange, atm_inst.token, atm_inst.trading_symbol)
    qw = await broker.get_quote(wing_inst.exchange, wing_inst.token, wing_inst.trading_symbol)
    acc = PaperAccount(
        user_id=user.id,
        initial_capital_inr=Decimal("2000000.00"),
        cash_balance_inr=Decimal("1900000.00"),
        reserved_margin_inr=Decimal("100000.00"),
        realized_pnl_inr=Decimal("0.00"),
    )
    db.add(acc)
    await db.flush()
    b_id = uuid.uuid4()
    entry_px = max(Decimal("50.00"), q.ltp)
    wing_px = max(Decimal("10.00"), min(entry_px * Decimal("0.50"), qw.ltp))
    db.add_all(
        [
            PaperPosition(
                paper_account_id=acc.id,
                basket_id=b_id,
                underlying_name="NIFTY",
                strategy_code="IRON_CONDOR",
                holding_mode="INTRADAY",
                exchange=atm_inst.exchange,
                trading_symbol=atm_inst.trading_symbol,
                symbol_token=atm_inst.token,
                side="SELL",
                quantity=atm_inst.lot_size * lots,
                average_entry_price=entry_px,
                current_price=(entry_px * Decimal("1.10")).quantize(Decimal("0.05")),
                stop_loss_price=(entry_px * Decimal("1.30")).quantize(Decimal("0.05")),
                target_price=(entry_px * Decimal("0.30")).quantize(Decimal("0.05")),
                unrealized_pnl_inr=Decimal("-1500.00"),
                status="OPEN",
                opened_at=datetime.now(UTC) - timedelta(minutes=20),
            ),
            PaperPosition(
                paper_account_id=acc.id,
                basket_id=b_id,
                underlying_name="NIFTY",
                strategy_code="BEAR_CALL_SPREAD",
                holding_mode="INTRADAY",
                exchange=wing_inst.exchange,
                trading_symbol=wing_inst.trading_symbol,
                symbol_token=wing_inst.token,
                side="BUY",
                quantity=wing_inst.lot_size * lots,
                average_entry_price=wing_px,
                current_price=wing_px,
                stop_loss_price=Decimal("0.05"),
                target_price=(wing_px * Decimal("2.00")).quantize(Decimal("0.05")),
                unrealized_pnl_inr=Decimal("0.00"),
                status="OPEN",
                opened_at=datetime.now(UTC) - timedelta(minutes=20),
            ),
        ]
    )
    await db.commit()
    return b_id, atm_inst, wing_inst


async def test_roll_legs_are_position_sized_and_roll_once_enforced(db_session):
    user = await _seed_user(db_session)
    broker = MockBrokerAdapter()
    b_id, atm_inst, _wing = await _seed_basket(db_session, user, broker, lots=2)

    cands = await scan_adjustment_candidates(db_session, broker, user_id=user.id)
    assert len(cands) >= 1
    staged = await stage_adjustment_proposal(
        db_session, broker, user_id=user.id, basket_id=str(b_id), adjustment_rule="ROLL_TESTED_SIDE"
    )
    assert staged["status"] == "PROPOSED"
    # Legs sized from the 2-lot open position, not fresh risk sizing
    assert all(leg["quantity"] == atm_inst.lot_size * 2 for leg in staged["legs"])

    # Approve + mark executed to consume the single allowed roll
    from app.models.trading import TradeProposal

    prop = await db_session.get(TradeProposal, uuid.UUID(staged["proposal_id"]))
    prop.status = "EXECUTED"
    await db_session.commit()
    with pytest.raises(SafetyViolationError) as exc:
        await stage_adjustment_proposal(
            db_session, broker, user_id=user.id, basket_id=str(b_id), adjustment_rule="ROLL_TESTED_SIDE"
        )
    assert exc.value.code == "ADJUSTMENT_ROLL_LIMIT"


async def test_two_x_credit_loss_stages_closing_basket(db_session):
    user = await _seed_user(db_session)
    broker = MockBrokerAdapter()
    b_id, atm_inst, wing_inst = await _seed_basket(db_session, user, broker, lots=1)
    staged = await stage_adjustment_proposal(
        db_session, broker, user_id=user.id, basket_id=str(b_id), adjustment_rule="TWO_X_CREDIT_LOSS"
    )
    legs = staged["legs"]
    assert len(legs) == 2
    by_symbol = {leg["trading_symbol"]: leg for leg in legs}
    # Short leg bought back, long wing sold: a closing basket, not a new spread
    assert by_symbol[atm_inst.trading_symbol]["side"] == "BUY"
    assert by_symbol[wing_inst.trading_symbol]["side"] == "SELL"
    # Buy-to-cover first
    assert legs[0]["side"] == "BUY"
