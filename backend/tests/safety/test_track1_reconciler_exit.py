"""Track-1 audit fixes: reconciler orphan fills (H-03), SL lifecycle
(H-22), orphan sweeper (H-07), partial-exit state (H-07), raw-status
reconciliation (CRIT-01), live-exit SL-cancel confirmation (H-03)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from app.brokers.base import (
    BrokerOrderRequest,
    BrokerOrderResult,
    BrokerOrderStatusItem,
    BrokerPositionItem,
    BrokerQuote,
    BrokerTradeItem,
)
from app.core.exceptions import BrokerError
from app.core.security import hash_password
from app.execution.live_exit import submit_live_position_exit
from app.execution.reconciler import _place_broker_stop_loss, reconcile_orders_and_trades
from app.models.risk import RiskEvent
from app.models.trading import (
    BrokerOrder,
    ExecutionIdempotencyClaim,
    Position,
    TradeApproval,
    TradeProposal,
)
from app.models.user import User

SYM = "NIFTY26JAN24500CE"
TOK = "12345"


class FakeBroker:
    adapter_name = "angel_one"

    def __init__(self):
        self.orders: list[BrokerOrderStatusItem] = []
        self.trades: list[BrokerTradeItem] = []
        self.positions: list[BrokerPositionItem] = []
        self.placed: list[BrokerOrderRequest] = []
        self.modified: list[tuple[str, BrokerOrderRequest]] = []
        self.cancelled: list[str] = []
        self.place_results: list[BrokerOrderResult] = []
        self.quote_fails = False
        self.sl_status: BrokerOrderStatusItem | None = None

    async def get_order_book(self):
        return list(self.orders)

    async def get_trade_book(self):
        return list(self.trades)

    async def get_positions(self):
        return list(self.positions)

    async def get_order_status(self, broker_order_id):
        if self.sl_status is not None and broker_order_id == self.sl_status.broker_order_id:
            return self.sl_status
        return next((o for o in self.orders if o.broker_order_id == broker_order_id), None)

    async def get_quote(self, exchange, token, trading_symbol):
        if self.quote_fails:
            raise BrokerError("quote feed down", code="HTTP_503")
        return BrokerQuote(
            exchange=exchange,
            token=token,
            trading_symbol=trading_symbol,
            ltp=Decimal("100.00"),
            bid_price=Decimal("99.50"),
            ask_price=Decimal("100.50"),
            quote_ts_utc=datetime.now(UTC),
        )

    async def place_order(self, order):
        self.placed.append(order)
        if self.place_results:
            return self.place_results.pop(0)
        oid = f"BRK_{uuid.uuid4().hex[:8]}"
        return BrokerOrderResult(accepted=True, broker_order_id=oid, status="SUBMITTED")

    async def modify_order(self, broker_order_id, order):
        self.modified.append((broker_order_id, order))
        return BrokerOrderResult(accepted=True, broker_order_id=broker_order_id, status="OPEN")

    async def cancel_order(self, broker_order_id, variety="NORMAL", **kw):
        self.cancelled.append(broker_order_id)
        return BrokerOrderResult(accepted=True, broker_order_id=broker_order_id, status="CANCEL_REQUESTED")


async def _user(db):
    user = User(
        email=f"rec-{uuid.uuid4().hex[:6]}@aioptions.in",
        username=f"rec_{uuid.uuid4().hex[:6]}",
        full_name="Rec Test",
        password_hash=hash_password("StrongPass#2026"),
        role="ADMIN",
    )
    db.add(user)
    await db.commit()
    return user


def _pos(user_id, **kw) -> Position:
    base = dict(
        user_id=user_id,
        trading_symbol=SYM,
        symbol_token=TOK,
        underlying_name="NIFTY",
        strategy_code="TEST",
        exchange="NFO",
        product_type="INTRADAY",
        holding_mode="INTRADAY",
        side="BUY",
        quantity=65,
        average_entry_price=Decimal("100.00"),
        current_price=Decimal("100.00"),
        stop_loss_price=Decimal("80.00"),
        target_price=Decimal("150.00"),
        status="OPEN",
    )
    base.update(kw)
    return Position(**base)


def _order_row(user_id, **kw) -> BrokerOrder:
    base = dict(
        user_id=user_id,
        idempotency_key=f"k-{uuid.uuid4().hex[:10]}",
        broker_name="angel_one",
        broker_order_id=f"OID_{uuid.uuid4().hex[:6]}",
        order_tag=f"T{uuid.uuid4().hex[:8]}",
        exchange="NFO",
        trading_symbol=SYM,
        symbol_token=TOK,
        side="BUY",
        order_type="LIMIT",
        product_type="INTRADAY",
        quantity=65,
        filled_quantity=0,
        limit_price=Decimal("100.00"),
        status="SUBMITTED",
        order_purpose="ENTRY",
    )
    base.update(kw)
    return BrokerOrder(**base)


def _status_item(order: BrokerOrder, status: str, filled: int = 0) -> BrokerOrderStatusItem:
    return BrokerOrderStatusItem(
        broker_order_id=order.broker_order_id,
        trading_symbol=order.trading_symbol,
        symbol_token=order.symbol_token,
        side=order.side,
        order_type=order.order_type,
        quantity=order.quantity,
        filled_quantity=filled,
        average_price=Decimal("100.00") if filled else None,
        status=status,
        order_tag=order.order_tag,
        updated_at_utc=datetime.now(UTC),
    )


def _trade(order: BrokerOrder, qty: int, side: str | None = None) -> BrokerTradeItem:
    return BrokerTradeItem(
        broker_trade_id=f"TRD_{uuid.uuid4().hex[:8]}",
        broker_order_id=order.broker_order_id,
        trading_symbol=order.trading_symbol,
        side=side or order.side,
        quantity=qty,
        fill_price=Decimal("100.00"),
        executed_at_utc=datetime.now(UTC),
    )


async def test_raw_trigger_pending_sl_reconciles_and_backfills(db_session):
    user = await _user(db_session)
    pos = _pos(user.id)
    db_session.add(pos)
    await db_session.flush()
    sl_order = _order_row(
        user.id, side="SELL", order_type="STOPLOSS_LIMIT", order_purpose="STOPLOSS", status="PENDING_SUBMIT"
    )
    db_session.add(sl_order)
    await db_session.commit()

    broker = FakeBroker()
    broker.orders = [_status_item(sl_order, "trigger pending")]
    rec = await reconcile_orders_and_trades(db_session, broker=broker, user_id=user.id)
    assert rec["checked"] == 1
    await db_session.refresh(sl_order)
    await db_session.refresh(pos)
    assert sl_order.status == "TRIGGER_PENDING"
    assert pos.sl_broker_order_id == sl_order.broker_order_id


async def test_exit_fill_without_open_position_never_creates_reverse(db_session):
    user = await _user(db_session)
    exit_order = _order_row(user.id, side="SELL", order_purpose="EXIT")
    db_session.add(exit_order)
    await db_session.commit()

    broker = FakeBroker()
    broker.orders = [_status_item(exit_order, "complete", filled=65)]
    broker.trades = [_trade(exit_order, 65)]
    await reconcile_orders_and_trades(db_session, broker=broker, user_id=user.id)

    positions = (await db_session.scalars(select(Position).where(Position.user_id == user.id))).all()
    assert positions == []
    ev = await db_session.scalar(
        select(RiskEvent).where(RiskEvent.user_id == user.id, RiskEvent.event_type == "OVERFILL_ORPHAN_FILL")
    )
    assert ev is not None
    # Flatten attempted: opposite side (BUY) order placed
    assert any(o.side == "BUY" and o.quantity == 65 for o in broker.placed)


async def test_overfill_excess_flattened_and_position_closed(db_session):
    user = await _user(db_session)
    pos = _pos(user.id, quantity=65)
    db_session.add(pos)
    exit_order = _order_row(user.id, side="SELL", order_purpose="EXIT", quantity=130)
    db_session.add(exit_order)
    await db_session.commit()

    broker = FakeBroker()
    broker.orders = [_status_item(exit_order, "complete", filled=130)]
    broker.trades = [_trade(exit_order, 130)]
    await reconcile_orders_and_trades(db_session, broker=broker, user_id=user.id)

    await db_session.refresh(pos)
    assert pos.status == "CLOSED"
    ev = await db_session.scalar(
        select(RiskEvent).where(RiskEvent.user_id == user.id, RiskEvent.event_type == "OVERFILL_ORPHAN_FILL")
    )
    assert ev is not None
    assert any(o.side == "BUY" and o.quantity == 65 for o in broker.placed)


async def test_partial_exit_keeps_exit_pending_while_order_working(db_session):
    user = await _user(db_session)
    pos = _pos(user.id, quantity=130, sl_broker_order_id="SL1")
    db_session.add(pos)
    exit_order = _order_row(user.id, side="SELL", order_purpose="EXIT", quantity=130)
    db_session.add(exit_order)
    await db_session.commit()

    broker = FakeBroker()
    broker.orders = [_status_item(exit_order, "open", filled=65)]
    broker.trades = [_trade(exit_order, 65)]
    await reconcile_orders_and_trades(db_session, broker=broker, user_id=user.id)

    await db_session.refresh(pos)
    assert pos.quantity == 65
    assert pos.status == "EXIT_PENDING"


async def test_sl_retry_after_rejection_does_not_crash_on_unique_key(db_session):
    user = await _user(db_session)
    pos = _pos(user.id)
    db_session.add(pos)
    entry_order = _order_row(user.id)
    db_session.add(entry_order)
    await db_session.commit()

    broker = FakeBroker()
    broker.place_results = [
        BrokerOrderResult(accepted=False, broker_order_id=None, status="REJECTED", message="SL rejected"),
        BrokerOrderResult(accepted=True, broker_order_id="SL_OK", status="TRIGGER_PENDING"),
    ]
    first = await _place_broker_stop_loss(db_session, broker=broker, user_id=user.id, order=entry_order, pos=pos)
    assert first is None
    await db_session.commit()
    second = await _place_broker_stop_loss(db_session, broker=broker, user_id=user.id, order=entry_order, pos=pos)
    assert second == "SL_OK"
    keys = (
        await db_session.scalars(
            select(BrokerOrder.idempotency_key).where(BrokerOrder.order_purpose == "STOPLOSS")
        )
    ).all()
    assert len(keys) == 2 and len(set(keys)) == 2


async def test_orphan_pending_submit_swept_and_proposal_released(db_session):
    from datetime import date

    from app.models.strategy import StrategyTemplate, StrategyVersion

    user = await _user(db_session)
    tpl = StrategyTemplate(
        strategy_code=f"TEST_{uuid.uuid4().hex[:6]}",
        name="Test",
        category="BUYING",
        trading_style="INTRADAY",
        description="test",
    )
    db_session.add(tpl)
    await db_session.flush()
    ver = StrategyVersion(template_id=tpl.id, version="1")
    db_session.add(ver)
    await db_session.flush()
    now = datetime.now(UTC)
    proposal = TradeProposal(
        user_id=user.id,
        strategy_version_id=ver.id,
        underlying_name="NIFTY",
        trading_symbol=SYM,
        expiry_date=date(2026, 1, 29),
        strike_price=Decimal("24500"),
        option_type="CE",
        side="BUY",
        quantity=65,
        proposed_entry_price=Decimal("100.00"),
        stop_loss_price=Decimal("80.00"),
        target_price=Decimal("150.00"),
        max_loss_inr=Decimal("1300.00"),
        estimated_margin_inr=Decimal("6500.00"),
        reward_to_risk=Decimal("2.5"),
        data_timestamp=now,
        expires_at=now + timedelta(hours=1),
        binding_hash="test-hash",
        status="EXECUTING",
        execution_mode="LIVE_APPROVAL_REQUIRED",
    )
    db_session.add(proposal)
    await db_session.flush()
    approval = TradeApproval(
        proposal_id=proposal.id,
        user_id=user.id,
        decision="APPROVED",
        bound_hash="test-hash",
        approval_expires_at=now + timedelta(hours=1),
    )
    db_session.add(approval)
    await db_session.flush()
    claim = ExecutionIdempotencyClaim(
        idempotency_key=f"approval-{approval.id}",
        user_id=user.id,
        proposal_id=proposal.id,
        approval_id=approval.id,
        status="CLAIMED",
    )
    db_session.add(claim)
    order = _order_row(
        user.id, status="PENDING_SUBMIT", broker_order_id=None, proposal_id=proposal.id, approval_id=approval.id
    )
    db_session.add(order)
    await db_session.commit()
    old = datetime.now(UTC) - timedelta(minutes=10)
    await db_session.execute(update(BrokerOrder).where(BrokerOrder.id == order.id).values(created_at=old))
    await db_session.commit()

    broker = FakeBroker()  # empty books + positions: verified absent
    await reconcile_orders_and_trades(db_session, broker=broker, user_id=user.id)

    await db_session.refresh(order)
    await db_session.refresh(proposal)
    assert order.status == "NOT_SUBMITTED"
    assert proposal.status == "APPROVED"
    remaining_claim = await db_session.scalar(
        select(ExecutionIdempotencyClaim).where(ExecutionIdempotencyClaim.proposal_id == proposal.id)
    )
    assert remaining_claim is None


async def test_live_exit_aborts_when_sl_filled_during_cancel(db_session):
    user = await _user(db_session)
    pos = _pos(user.id, sl_broker_order_id="SL_FILLED")
    db_session.add(pos)
    await db_session.commit()

    broker = FakeBroker()
    broker.sl_status = BrokerOrderStatusItem(
        broker_order_id="SL_FILLED",
        trading_symbol=SYM,
        symbol_token=TOK,
        side="SELL",
        order_type="STOPLOSS_LIMIT",
        quantity=65,
        filled_quantity=65,
        average_price=Decimal("80.00"),
        status="complete",
        order_tag="SLX",
        updated_at_utc=datetime.now(UTC),
    )
    res = await submit_live_position_exit(db_session, broker=broker, pos=pos, user_id=user.id, reason="TEST")
    assert res["status"] == "EXIT_PENDING"
    assert broker.placed == []  # no second exit submitted


async def test_live_exit_quote_failure_restores_position_and_keeps_sl(db_session):
    user = await _user(db_session)
    pos = _pos(user.id, sl_broker_order_id="SL_KEEP")
    db_session.add(pos)
    await db_session.commit()

    broker = FakeBroker()
    broker.quote_fails = True
    with pytest.raises(BrokerError):
        await submit_live_position_exit(db_session, broker=broker, pos=pos, user_id=user.id, reason="TEST")
    await db_session.refresh(pos)
    assert pos.status == "OPEN"
    assert broker.cancelled == []  # SL untouched on quote failure
