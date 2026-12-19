"""Track-1 audit fixes: monitor containment + basket discipline +
EXIT_REJECTED recovery (H-04/H-06/H-08), kill-switch coverage (H-05),
in-flight exposure (H-09), square-off blockers (M-19)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.brokers.base import (
    BrokerOrderRequest,
    BrokerOrderResult,
    BrokerOrderStatusItem,
    BrokerQuote,
    BrokerTradeItem,
)
from app.core.exceptions import BrokerError, ConflictError
from app.core.security import hash_password
from app.execution.live_monitor import LivePositionMonitor
from app.execution.square_off import build_square_off_preview, execute_square_off_all
from app.models.trading import BrokerOrder, Position
from app.models.user import User
from app.risk.kill_switch import activate_kill_switch, count_open_baskets, deactivate_kill_switch, list_open_symbols

SYM = "NIFTY26JAN24500CE"
TOK = "12345"


class FakeBroker:
    adapter_name = "angel_one"

    def __init__(self):
        self.orders: list[BrokerOrderStatusItem] = []
        self.trades: list[BrokerTradeItem] = []
        self.placed: list[BrokerOrderRequest] = []
        self.cancelled: list[str] = []
        self.quote_map: dict[str, Decimal] = {}
        self.fail_quote_for: set[str] = set()
        self.reject_exits = False

    async def get_order_book(self):
        return list(self.orders)

    async def get_trade_book(self):
        return list(self.trades)

    async def get_positions(self):
        return []

    async def get_funds(self):
        from app.brokers.base import BrokerFunds

        return BrokerFunds(
            available_cash_inr=Decimal("50000"),
            net_available_inr=Decimal("50000"),
            utilized_margin_inr=Decimal("0"),
        )

    async def get_order_status(self, broker_order_id):
        return next((o for o in self.orders if o.broker_order_id == broker_order_id), None)

    async def get_quote(self, exchange, token, trading_symbol):
        if trading_symbol in self.fail_quote_for:
            raise BrokerError("quote down", code="HTTP_503")
        ltp = self.quote_map.get(trading_symbol, Decimal("100.00"))
        return BrokerQuote(
            exchange=exchange,
            token=token,
            trading_symbol=trading_symbol,
            ltp=ltp,
            bid_price=ltp - Decimal("0.50"),
            ask_price=ltp + Decimal("0.50"),
            quote_ts_utc=datetime.now(UTC),
        )

    async def place_order(self, order):
        self.placed.append(order)
        if self.reject_exits:
            return BrokerOrderResult(accepted=False, broker_order_id=None, status="REJECTED", message="RMS reject")
        oid = f"BRK_{uuid.uuid4().hex[:8]}"
        now = datetime.now(UTC)
        self.orders.append(
            BrokerOrderStatusItem(
                broker_order_id=oid,
                trading_symbol=order.trading_symbol,
                symbol_token=order.symbol_token,
                side=order.side,
                order_type=order.order_type,
                quantity=order.quantity,
                filled_quantity=order.quantity,
                average_price=order.price or Decimal("100.00"),
                status="COMPLETE",
                order_tag=order.order_tag,
                updated_at_utc=now,
            )
        )
        self.trades.append(
            BrokerTradeItem(
                broker_trade_id=f"TRD_{uuid.uuid4().hex[:8]}",
                broker_order_id=oid,
                trading_symbol=order.trading_symbol,
                side=order.side,
                quantity=order.quantity,
                fill_price=order.price or Decimal("100.00"),
                executed_at_utc=now,
            )
        )
        return BrokerOrderResult(accepted=True, broker_order_id=oid, status="SUBMITTED")

    async def modify_order(self, broker_order_id, order):
        return BrokerOrderResult(accepted=True, broker_order_id=broker_order_id, status="OPEN")

    async def cancel_order(self, broker_order_id, variety="NORMAL", **kw):
        self.cancelled.append(broker_order_id)
        for o in self.orders:
            if o.broker_order_id == broker_order_id:
                o.status = "CANCELLED"
        return BrokerOrderResult(accepted=True, broker_order_id=broker_order_id, status="CANCEL_REQUESTED")


async def _user(db):
    user = User(
        email=f"mon-{uuid.uuid4().hex[:6]}@aioptions.in",
        username=f"mon_{uuid.uuid4().hex[:6]}",
        full_name="Mon Test",
        password_hash=hash_password("StrongPass#2026"),
        role="ADMIN",
    )
    db.add(user)
    await db.commit()
    return user


def _pos(user_id, symbol=SYM, token=TOK, **kw) -> Position:
    base = dict(
        user_id=user_id,
        trading_symbol=symbol,
        symbol_token=token,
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


async def test_monitor_one_bad_quote_does_not_abort_cycle(db_session):
    user = await _user(db_session)
    bad = _pos(user.id, symbol="BADCE", token="999")
    good = _pos(user.id)
    db_session.add_all([bad, good])
    await db_session.commit()

    broker = FakeBroker()
    broker.fail_quote_for = {"BADCE"}
    broker.quote_map[SYM] = Decimal("75.00")  # below SL 80 -> exit good position
    monitor = LivePositionMonitor(broker)
    # avoid instrument-dependent paths: no Instrument rows exist, monitor
    # falls back to broker.get_quote directly.
    res = await monitor.monitor_user_positions(db_session, user_id=user.id)
    assert res["checked_positions"] == 2
    assert len(res["exited"]) == 1
    assert res["exited"][0]["status"] == "EXIT_PENDING"


async def test_monitor_basket_leg_sl_exits_whole_basket_short_first(db_session):
    user = await _user(db_session)
    basket_id = uuid.uuid4()
    hedge = _pos(user.id, symbol="NIFTY26JAN24000PE", token="111", side="BUY", basket_id=basket_id,
                 stop_loss_price=Decimal("70.00"))
    short = _pos(user.id, symbol="NIFTY26JAN24500PE", token="222", side="SELL", basket_id=basket_id,
                 stop_loss_price=Decimal("135.00"), target_price=Decimal("50.00"))
    db_session.add_all([hedge, short])
    await db_session.commit()

    broker = FakeBroker()
    broker.quote_map["NIFTY26JAN24000PE"] = Decimal("60.00")  # hedge SL hit (decayed wing)
    broker.quote_map["NIFTY26JAN24500PE"] = Decimal("100.00")
    monitor = LivePositionMonitor(broker)
    res = await monitor.monitor_user_positions(db_session, user_id=user.id)
    # Whole basket exited, short (buy-to-cover) first
    assert len(res["exited"]) == 2
    placed_symbols = [o.trading_symbol for o in broker.placed]
    assert placed_symbols[0] == "NIFTY26JAN24500PE"
    assert placed_symbols[1] == "NIFTY26JAN24000PE"


async def test_monitor_exit_rejected_retried(db_session):
    user = await _user(db_session)
    pos = _pos(user.id, status="EXIT_REJECTED")
    db_session.add(pos)
    await db_session.commit()

    broker = FakeBroker()
    monitor = LivePositionMonitor(broker)
    res = await monitor.monitor_user_positions(db_session, user_id=user.id)
    assert len(res["exited"]) == 1
    assert res["exited"][0]["status"] == "EXIT_PENDING"


async def test_kill_switch_flattens_exit_rejected_and_blocks_deactivation(db_session):
    user = await _user(db_session)
    pos = _pos(user.id, status="EXIT_REJECTED")
    db_session.add(pos)
    pending = BrokerOrder(
        user_id=user.id,
        idempotency_key=f"ks-{uuid.uuid4().hex[:8]}",
        broker_name="angel_one",
        broker_order_id="OID_KS",
        order_tag="KS1",
        exchange="NFO",
        trading_symbol=SYM,
        symbol_token=TOK,
        side="BUY",
        order_type="LIMIT",
        product_type="INTRADAY",
        quantity=65,
        status="PENDING_FILL",
        order_purpose="ENTRY",
    )
    db_session.add(pending)
    await db_session.commit()

    broker = FakeBroker()
    broker.orders = [
        BrokerOrderStatusItem(
            broker_order_id="OID_KS",
            trading_symbol=SYM,
            symbol_token=TOK,
            side="BUY",
            order_type="LIMIT",
            quantity=65,
            filled_quantity=0,
            status="OPEN",
            order_tag="KS1",
            updated_at_utc=datetime.now(UTC),
        )
    ]
    out = await activate_kill_switch(db_session, user_id=user.id, trigger_source="MANUAL", reason="test", broker=broker)
    assert out["kill_switch_active"] is True
    assert "OID_KS" in broker.cancelled
    await db_session.refresh(pending)
    assert pending.status == "CANCELLED"
    assert out["flattened_positions_count"] >= 1

    # Deactivation blocked while UNCERTAIN_RECONCILE exists
    uncertain = BrokerOrder(
        user_id=user.id,
        idempotency_key=f"ks-{uuid.uuid4().hex[:8]}",
        broker_name="angel_one",
        broker_order_id="OID_U",
        order_tag="KS2",
        exchange="NFO",
        trading_symbol=SYM,
        symbol_token=TOK,
        side="BUY",
        order_type="LIMIT",
        product_type="INTRADAY",
        quantity=65,
        status="UNCERTAIN_RECONCILE",
        order_purpose="ENTRY",
    )
    db_session.add(uncertain)
    await db_session.commit()
    with pytest.raises(ConflictError):
        await deactivate_kill_switch(db_session, user_id=user.id, reason="test")


async def test_inflight_exposure_counts_toward_baskets_and_symbols(db_session):
    user = await _user(db_session)
    order = BrokerOrder(
        user_id=user.id,
        idempotency_key=f"if-{uuid.uuid4().hex[:8]}",
        broker_name="angel_one",
        broker_order_id="OID_IF",
        order_tag="IF1",
        exchange="NFO",
        trading_symbol=SYM,
        symbol_token=TOK,
        side="BUY",
        order_type="LIMIT",
        product_type="INTRADAY",
        quantity=65,
        status="SUBMITTED",
        order_purpose="ENTRY",
    )
    db_session.add(order)
    await db_session.commit()
    assert await count_open_baskets(db_session, user_id=user.id, execution_mode="LIVE") == 1
    assert SYM in await list_open_symbols(db_session, user_id=user.id, execution_mode="LIVE")


async def test_square_off_preview_surfaces_blockers_and_cancels_entries(db_session):
    user = await _user(db_session)
    pos = _pos(user.id)
    db_session.add(pos)
    pending = BrokerOrder(
        user_id=user.id,
        idempotency_key=f"so-{uuid.uuid4().hex[:8]}",
        broker_name="angel_one",
        broker_order_id="OID_SO",
        order_tag="SO1",
        exchange="NFO",
        trading_symbol="NIFTY26JAN25000CE",
        symbol_token="333",
        side="BUY",
        order_type="LIMIT",
        product_type="INTRADAY",
        quantity=65,
        status="OPEN",
        order_purpose="ENTRY",
    )
    db_session.add(pending)
    await db_session.commit()

    broker = FakeBroker()
    broker.orders = [
        BrokerOrderStatusItem(
            broker_order_id="OID_SO",
            trading_symbol="NIFTY26JAN25000CE",
            symbol_token="333",
            side="BUY",
            order_type="LIMIT",
            quantity=65,
            filled_quantity=0,
            status="OPEN",
            order_tag="SO1",
            updated_at_utc=datetime.now(UTC),
        )
    ]
    preview = await build_square_off_preview(db_session, user_id=user.id)
    assert preview["has_blockers"] is True
    assert any(b["kind"] == "PENDING_ENTRY_ORDER" for b in preview["blockers"])

    out = await execute_square_off_all(
        db_session, broker=broker, user_id=user.id, snapshot_hash=preview["snapshot_hash"]
    )
    assert "OID_SO" in broker.cancelled
    assert out["submitted_count"] == 1
    assert out["results"][0]["status"] == "EXIT_SUBMITTED"
