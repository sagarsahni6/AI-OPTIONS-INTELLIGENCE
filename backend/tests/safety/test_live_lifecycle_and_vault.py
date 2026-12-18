from __future__ import annotations

import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

import pyotp
from httpx import AsyncClient
from sqlalchemy import select

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import (
    BrokerOrderRequest,
    BrokerOrderResult,
    BrokerOrderStatusItem,
    BrokerTradeItem,
)
from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db, reset_broker_adapter
from app.core.config import clear_runtime_overrides, get_settings
from app.core.security import hash_password
from app.execution.approval_service import ProposalApprovalService
from app.execution.live_monitor import LivePositionMonitor
from app.execution.reconciler import reconcile_orders_and_trades
from app.models.market import Instrument
from app.models.paper import PaperPosition
from app.models.risk import DailyRiskSnapshot, RiskProfile
from app.models.trading import BrokerOrder, Position, PositionEvent, TradeJournal
from app.models.user import EncryptedBrokerCredential, User
from app.paper_trading.engine import PaperTradingEngine
from app.risk.kill_switch import count_open_baskets


class _LifecycleBroker(MockBrokerAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.reject_next_exit = False
        self.synthetic_orders: list[BrokerOrderStatusItem] = []
        self.synthetic_trades: list[BrokerTradeItem] = []

    async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
        if self.reject_next_exit:
            self.reject_next_exit = False
            return BrokerOrderResult(
                accepted=False,
                uncertain=False,
                broker_order_id=None,
                status="REJECTED",
                message="RMS margin shortfall on test exit",
                raw_response={"rejected": True},
            )
        oid = f"BRK_{uuid.uuid4().hex[:8]}"
        now = datetime.now(UTC)
        self.synthetic_orders.append(
            BrokerOrderStatusItem(
                broker_order_id=oid,
                trading_symbol=order.trading_symbol,
                symbol_token=order.symbol_token,
                side=order.side,
                order_type=order.order_type,
                quantity=order.quantity,
                status="COMPLETE",
                filled_quantity=order.quantity,
                average_price=order.price or Decimal("110.00"),
                order_tag=order.order_tag,
                updated_at_utc=now,
            )
        )
        self.synthetic_trades.append(
            BrokerTradeItem(
                broker_order_id=oid,
                broker_trade_id=f"TRD_{uuid.uuid4().hex[:8]}",
                trading_symbol=order.trading_symbol,
                side=order.side,
                quantity=order.quantity,
                fill_price=order.price or Decimal("110.00"),
                executed_at_utc=now,
            )
        )
        return BrokerOrderResult(
            accepted=True,
            uncertain=False,
            broker_order_id=oid,
            status="SUBMITTED",
            message="Order accepted",
            raw_response={"orderid": oid},
        )

    async def get_order_book(self) -> list[BrokerOrderStatusItem]:
        return list(self.synthetic_orders)

    async def get_trade_book(self) -> list[BrokerTradeItem]:
        return list(self.synthetic_trades)


async def test_live_exit_reconciliation_retry_and_swing_monitor(db_session) -> None:
    user = User(
        email="lifecycle@aioptions.in",
        username="lifecycle_admin",
        full_name="Lifecycle Admin",
        password_hash=hash_password("StrongPass#2026"),
        role="ADMIN",
    )
    db_session.add(user)
    await db_session.commit()

    broker = _LifecycleBroker()
    svc = ProposalApprovalService(broker)
    await svc.market_svc.sync_instruments(db_session)
    chain = await svc.market_svc.get_option_chain_raw(db_session, "NIFTY")
    atm = min(chain["strikes"], key=lambda s: abs(Decimal(str(s["strike_price"])) - Decimal(str(chain["atm_strike"]))))
    ce = atm["CE"]
    ltp = Decimal(str(ce["ltp"]))
    inst = await db_session.scalar(select(Instrument).where(Instrument.trading_symbol == ce["trading_symbol"]))
    assert inst is not None

    open_pos = Position(
        user_id=user.id,
        trading_symbol=inst.trading_symbol,
        symbol_token=inst.token,
        underlying_name="NIFTY",
        strategy_code="TEST_SWING",
        exchange=inst.exchange,
        product_type="CARRYFORWARD",
        holding_mode="SWING",
        side="BUY",
        quantity=inst.lot_size,
        average_entry_price=ltp,
        current_price=ltp,
        stop_loss_price=max(Decimal("0.05"), ltp - Decimal("50.00")),
        target_price=ltp + Decimal("200.00"),
        status="OPEN",
    )
    db_session.add(open_pos)
    await db_session.commit()

    monitor = LivePositionMonitor(broker)
    # 15:32 IST day BEFORE expiry -> SWING position MUST NOT auto-exit at 15:30 EOD
    eod_day = (inst.expiry_date - timedelta(days=1)) if inst.expiry_date else datetime.now(UTC).date()
    eod_utc = datetime.combine(eod_day, time(10, 2), tzinfo=UTC)  # 15:32 IST
    swing_res = await monitor.monitor_user_positions(db_session, user_id=user.id, now_override_utc=eod_utc)
    assert swing_res["checked_positions"] == 1
    assert swing_res["exited"] == []

    # Switching to INTRADAY triggers 15:30 EOD flatten cleanly via marketable LIMIT exit
    open_pos.holding_mode = "INTRADAY"
    open_pos.product_type = "INTRADAY"
    # First attempt rejected -> EXIT_REJECTED; second attempt accepted -> EXIT_PENDING -> reconciler -> CLOSED
    broker.reject_next_exit = True
    intraday_res = await monitor.monitor_user_positions(db_session, user_id=user.id, now_override_utc=eod_utc)
    assert len(intraday_res["exited"]) == 1
    assert intraday_res["exited"][0]["status"] == "EXIT_REJECTED"

    from app.execution.live_exit import submit_live_position_exit

    retry_res = await submit_live_position_exit(
        db_session, broker=broker, pos=open_pos, user_id=user.id, reason="RETRY"
    )
    assert retry_res["status"] == "EXIT_PENDING"
    assert retry_res["broker_accepted"] is True

    exit_orders = (await db_session.scalars(select(BrokerOrder).where(BrokerOrder.user_id == user.id))).all()
    assert len(exit_orders) == 2

    rec = await reconcile_orders_and_trades(db_session, broker=broker, user_id=user.id)
    assert rec["fills_recorded"] == 1
    assert rec["closed_positions"] == 1

    await db_session.refresh(open_pos)
    assert open_pos.status == "CLOSED"
    assert open_pos.closed_at is not None

    j_entry = await db_session.scalar(select(TradeJournal).where(TradeJournal.user_id == user.id))
    assert j_entry is not None
    assert j_entry.execution_mode == "LIVE"
    snap = await db_session.scalar(
        select(DailyRiskSnapshot).where(
            DailyRiskSnapshot.user_id == user.id, DailyRiskSnapshot.execution_mode == "LIVE"
        )
    )
    assert snap is not None
    ev_closed = await db_session.scalar(
        select(PositionEvent).where(
            PositionEvent.position_id == open_pos.id, PositionEvent.event_type == "POSITION_CLOSED"
        )
    )
    assert ev_closed is not None


async def test_paper_short_slippage_basket_mtm_and_counting(db_session) -> None:
    user = User(
        email="paper_adv@aioptions.in",
        username="paper_adv",
        full_name="Paper Adv",
        password_hash=hash_password("StrongPass#2026"),
        role="TRADER",
    )
    db_session.add(user)
    await db_session.flush()
    profile = RiskProfile(
        user_id=user.id,
        capital_inr=Decimal("500000.00"),
        risk_per_trade_pct=Decimal("1.00"),
        max_risk_per_trade_pct=Decimal("1.50"),
        daily_loss_limit_pct=Decimal("5.00"),
        weekly_loss_limit_pct=Decimal("10.00"),
        max_simultaneous_positions=2,
        consecutive_loss_pause_count=5,
    )
    db_session.add(profile)
    await db_session.commit()

    broker = MockBrokerAdapter()
    engine = PaperTradingEngine(broker, slippage_bps=Decimal("100.0"))  # 1% slippage for crisp verification
    await engine.market_svc.sync_instruments(db_session)

    acc = await engine.get_or_create_account(db_session, user.id)
    assert acc.initial_capital_inr == Decimal("500000.00")

    chain = await engine.market_svc.get_option_chain_raw(db_session, "NIFTY")
    strikes = sorted(chain["strikes"], key=lambda s: float(s["strike_price"]))
    mid_idx = len(strikes) // 2
    short_ce = strikes[mid_idx]["CE"]["trading_symbol"]
    long_ce = strikes[min(len(strikes) - 1, mid_idx + 2)]["CE"]["trading_symbol"]

    # Submit SWING credit basket with wide SL first -> counts as ONE logical position & stays open at 15:28 IST!
    basket = await engine.submit_basket(
        db_session,
        user_id=user.id,
        legs=[
            {"trading_symbol": long_ce, "side": "BUY"},
            {"trading_symbol": short_ce, "side": "SELL"},
        ],
        lots=1,
        strategy_code="BEAR_CALL_SPREAD",
        holding_mode="SWING",
        basket_stop_loss_inr=Decimal("-5000.00"),
        basket_target_inr=Decimal("5000.00"),
    )
    assert await count_open_baskets(db_session, user_id=user.id, execution_mode="PAPER", paper_account_id=acc.id) == 1

    # Verify short exit slippage buys back >= ask
    legs_rows = (
        await db_session.scalars(select(PaperPosition).where(PaperPosition.basket_id == uuid.UUID(basket["basket_id"])))
    ).all()
    short_leg = next(p for p in legs_rows if p.side == "SELL")
    q = await broker.get_quote("NFO", short_leg.symbol_token, short_leg.trading_symbol)
    ask_base = q.ask_price or q.ltp
    res = await engine.exit_position(db_session, user_id=user.id, position_id=short_leg.id)
    assert Decimal(res["exit_price"]) >= ask_base

    # Monitor at 15:28 IST day before expiry must NOT auto-exit SWING leg when basket SL isn't hit
    long_leg = next(p for p in legs_rows if p.side == "BUY")
    eod_day = (long_leg.expiry_date - timedelta(days=1)) if long_leg.expiry_date else datetime.now(UTC).date()
    eod_utc = datetime.combine(eod_day, time(9, 58), tzinfo=UTC)  # 15:28 IST
    actions_eod = await engine.monitor_open_positions(db_session, user_id=user.id, now_override_utc=eod_utc)
    assert actions_eod == []
    await db_session.refresh(long_leg)
    assert long_leg.status == "OPEN"

    # Tighten basket SL to trigger automatic basket exit on next monitor cycle
    long_leg.basket_stop_loss_inr = Decimal("1000.00")
    await db_session.commit()
    actions_bsl = await engine.monitor_open_positions(db_session, user_id=user.id, now_override_utc=eod_utc)
    assert len(actions_bsl) == 1
    assert actions_bsl[0]["exit_reason"] == "BASKET_STOP_LOSS_TRIGGERED"

    # Verify proposal approval service computes accurate multi-leg R:R
    svc = ProposalApprovalService(broker)
    prop = await svc.create_proposal(
        db_session,
        user_id=user.id,
        trading_symbol=short_ce,
        strategy_code="BULL_CALL_SPREAD",
        side="BUY",
        holding_mode="SWING",
        legs_override=[
            {"trading_symbol": short_ce, "side": "BUY"},
            {"trading_symbol": long_ce, "side": "SELL"},
        ],
    )
    assert prop.holding_mode == "SWING"
    assert prop.product_type == "CARRYFORWARD"
    assert prop.reward_to_risk > Decimal("0.00")


async def test_vault_priming_and_system_mode_endpoint(client: AsyncClient, db_session) -> None:
    try:
        clear_runtime_overrides()
        reset_broker_adapter()
        await client.post(
            "/api/v1/auth/bootstrap",
            json={
                "email": "mode_admin@aioptions.in",
                "username": "mode_admin",
                "full_name": "Mode Admin",
                "password": "StrongPassword#2026",
            },
        )
        login = await client.post(
            "/api/v1/auth/login",
            json={"identifier": "mode_admin", "password": "StrongPassword#2026"},
        )
        raw_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        mfa_setup = await client.post("/api/v1/auth/mfa/setup", headers=raw_headers, json={})
        assert mfa_setup.status_code == 200
        mfa_secret = mfa_setup.json()["secret"]
        assert (
            await client.post(
                "/api/v1/auth/mfa/verify",
                headers=raw_headers,
                json={"code": pyotp.TOTP(mfa_secret).now()},
            )
        ).status_code == 200
        mfa_login = await client.post(
            "/api/v1/auth/login",
            json={
                "identifier": "mode_admin",
                "password": "StrongPassword#2026",
                "mfa_code": pyotp.TOTP(mfa_secret).now(),
            },
        )
        assert mfa_login.status_code == 200
        headers = {"Authorization": f"Bearer {mfa_login.json()['access_token']}"}

        # Store broker vault credentials via API -> immediately primes runtime settings
        cred_res = await client.put(
            "/api/v1/compliance/broker-credentials",
            headers=headers,
            json={
                "api_key": "vault_test_key_123",
                "client_id": "VCLIENT01",
                "password_or_pin": "4321",
                "totp_secret": "JBSWY3DPEHPK3PXP",
                "static_ip_registered": "203.0.113.10",
            },
        )
        assert cred_res.status_code == 200
        assert cred_res.json()["vault_primed"] is True
        assert get_settings().angel_client_id == "VCLIENT01"

        # Verify direct DB priming after clearing runtime overrides
        clear_runtime_overrides()
        assert await prime_broker_credentials_from_db(db_session) is True
        assert get_settings().angel_api_key == "vault_test_key_123"
        row = await db_session.scalar(select(EncryptedBrokerCredential))
        assert row is not None

        # Switching to LIVE without confirmed=true fails
        unconfirmed = await client.post(
            "/api/v1/system/mode",
            headers=headers,
            json={
                "trading_mode": "LIVE_APPROVAL_REQUIRED",
                "broker_adapter": "angel_one",
                "live_execution_enabled": True,
                "confirmed": False,
                "reason": "Testing guard",
            },
        )
        assert unconfirmed.status_code in {400, 403, 422}

        # Switching back to PAPER succeeds cleanly
        paper_ok = await client.post(
            "/api/v1/system/mode",
            headers=headers,
            json={
                "trading_mode": "PAPER",
                "broker_adapter": "mock",
                "live_execution_enabled": False,
                "confirmed": True,
                "reason": "Back to paper",
            },
        )
        assert paper_ok.status_code == 200
        assert paper_ok.json()["trading_mode"] == "PAPER"
        assert get_broker_adapter().adapter_name == "mock"
    finally:
        clear_runtime_overrides()
        reset_broker_adapter()
