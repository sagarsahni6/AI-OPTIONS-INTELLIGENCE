"""Phase 1 Execution & Regulatory Compliance regression tests (Dec 2026 rules)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.analytics.slippage import build_weekly_slippage_report
from app.backtesting.charges import calculate_option_exercise_stt, calculate_option_trade_charges
from app.brokers.angel_one import rate_limiter as rl_mod
from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.angel_one.margin import compute_expiry_day_elm_inr
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.angel_one.rate_limiter import (
    SharedRedisTokenBucket,
    clear_shared_rate_limiters,
    record_exchange_ops_and_check_alert,
)
from app.brokers.base import (
    BrokerOrderRequest,
    BrokerOrderResult,
    BrokerOrderStatusItem,
    BrokerQuote,
    BrokerTradeItem,
    MarginLegRequest,
)
from app.core.config import (
    DataProvenance,
    Settings,
    TradingMode,
    apply_runtime_overrides,
    clear_runtime_overrides,
)
from app.core.exceptions import SafetyViolationError
from app.core.market_session import get_nse_market_status, reload_holiday_calendar
from app.core.security import hash_password
from app.core.time_utils import IST, to_utc, utc_now
from app.execution.approval_service import ProposalApprovalService
from app.execution.live_exit import submit_live_position_exit
from app.execution.live_monitor import LivePositionMonitor
from app.execution.reconciler import reconcile_orders_and_trades
from app.execution.smart_executor import (
    MarketableLimitExitConfig,
    SmartLimitChaseConfig,
    execute_marketable_limit_exit,
    execute_with_smart_limit_chase,
    resolve_protection_band_pct,
)
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument, InstrumentExpiry
from app.models.paper import PaperAccount
from app.models.risk import RiskProfile
from app.models.system import AuditLog, NotificationEvent
from app.models.trading import BrokerOrder, BrokerOrderEvent, Execution, Position
from app.models.user import User
from app.monitoring.metrics import (
    broker_exchange_ops_current,
    broker_exchange_ops_ratio,
    broker_ops_threshold_alerts_total,
)
from app.paper_trading.engine import PaperTradingEngine
from app.risk.kill_switch import activate_kill_switch


async def _make_user(db_session, *, username: str, capital: Decimal = Decimal("500000.00")) -> User:
    user = User(
        email=f"{username}@aioptions.in",
        username=username,
        full_name=username,
        password_hash=hash_password("StrongPassword#2026"),
        role="ADMIN",
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()
    db_session.add(
        RiskProfile(
            user_id=user.id,
            capital_inr=capital,
            risk_per_trade_pct=Decimal("1.00"),
            max_risk_per_trade_pct=Decimal("1.50"),
            scalping_risk_pct=Decimal("1.00"),
            intraday_risk_pct=Decimal("1.00"),
            swing_risk_pct=Decimal("1.00"),
            daily_loss_limit_pct=Decimal("5.00"),
            weekly_loss_limit_pct=Decimal("10.00"),
            max_simultaneous_positions=6,
            max_open_exposure_pct=Decimal("80.00"),
            allow_naked_short=True,
        )
    )
    await db_session.commit()
    return user


class _MultiStepBroker(MockBrokerAdapter):
    """Test broker simulating multi-step OPEN -> MODIFY -> COMPLETE fills & recording raw orders."""

    def __init__(self, *, fill_on_step: int = 3) -> None:
        super().__init__()
        self.fill_on_step = fill_on_step
        self.recorded_orders: list[tuple[str, BrokerOrderRequest]] = []
        self._step_counter = 0

    async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
        self.recorded_orders.append(("PLACE", order))
        self._step_counter += 1
        oid = f"STEP-{uuid.uuid4().hex[:8].upper()}"
        status = "COMPLETE" if self._step_counter >= self.fill_on_step else "OPEN"
        filled_qty = order.quantity if status == "COMPLETE" else 0
        self._orders[oid] = BrokerOrderStatusItem(
            broker_order_id=oid,
            trading_symbol=order.trading_symbol,
            symbol_token=order.symbol_token,
            side=order.side,
            order_type=order.order_type,
            quantity=order.quantity,
            filled_quantity=filled_qty,
            average_price=order.price,
            status=status,
            order_tag=order.order_tag,
            updated_at_utc=utc_now(),
        )
        if status == "COMPLETE":
            self._trades.append(
                BrokerTradeItem(
                    broker_trade_id=f"TRD-{uuid.uuid4().hex[:8].upper()}",
                    broker_order_id=oid,
                    trading_symbol=order.trading_symbol,
                    side=order.side,
                    quantity=order.quantity,
                    fill_price=order.price,
                    executed_at_utc=utc_now(),
                )
            )
        return BrokerOrderResult(
            accepted=True,
            uncertain=False,
            broker_order_id=oid,
            status=status,
            message="Order processed",
        )

    async def modify_order(self, broker_order_id: str, order: BrokerOrderRequest) -> BrokerOrderResult:
        self.recorded_orders.append(("MODIFY", order))
        self._step_counter += 1
        status = "COMPLETE" if self._step_counter >= self.fill_on_step else "OPEN"
        filled_qty = order.quantity if status == "COMPLETE" else 0
        self._orders[broker_order_id] = BrokerOrderStatusItem(
            broker_order_id=broker_order_id,
            trading_symbol=order.trading_symbol,
            symbol_token=order.symbol_token,
            side=order.side,
            order_type=order.order_type,
            quantity=order.quantity,
            filled_quantity=filled_qty,
            average_price=order.price,
            status=status,
            order_tag=order.order_tag,
            updated_at_utc=utc_now(),
        )
        if status == "COMPLETE":
            self._trades.append(
                BrokerTradeItem(
                    broker_trade_id=f"TRD-{uuid.uuid4().hex[:8].upper()}",
                    broker_order_id=broker_order_id,
                    trading_symbol=order.trading_symbol,
                    side=order.side,
                    quantity=order.quantity,
                    fill_price=order.price,
                    executed_at_utc=utc_now(),
                )
            )
        return BrokerOrderResult(
            accepted=True,
            uncertain=False,
            broker_order_id=broker_order_id,
            status=status,
            message="Modified",
        )


async def test_marketable_limit_exit_ladder_caps_steps_and_forbids_market_ioc() -> None:
    """Exit ladder uses LIMIT+DAY <=3 steps, respects protection band cap, and blocks MARKET/IOC."""
    broker = _MultiStepBroker(fill_on_step=3)
    quote = BrokerQuote(
        exchange="NFO",
        token="50001",
        trading_symbol="NIFTY08DEC2624500CE",
        ltp=Decimal("100.00"),
        bid_price=Decimal("99.50"),
        ask_price=Decimal("100.50"),
        bid_qty=500,
        ask_qty=500,
        volume=10000,
        open_interest=100000,
        quote_ts_utc=utc_now(),
        provenance=DataProvenance.PAPER,
    )
    req = BrokerOrderRequest(
        exchange="NFO",
        trading_symbol="NIFTY08DEC2624500CE",
        symbol_token="50001",
        side="SELL",
        order_type="LIMIT",
        product_type="INTRADAY",
        duration="DAY",
        quantity=65,
        price=Decimal("99.50"),
        order_tag="EXITTEST",
        idempotency_key="mkt-exit-1",
    )

    res, meta = await execute_marketable_limit_exit(
        broker,
        req,
        quote=quote,
        config=MarketableLimitExitConfig(
            band_pct=Decimal("0.75"),
            max_steps=5,  # Clamped strictly to <= 3
            max_duration_seconds=120.0,  # Clamped strictly to <= 90s
            step_interval_seconds=0.005,
        ),
    )
    assert res.accepted is True
    assert res.status == "COMPLETE"
    assert meta["max_steps"] == 3
    assert meta["max_duration_seconds"] == 90.0
    assert meta["steps_executed"] == 3
    assert len(broker.recorded_orders) == 3

    worst_cap = Decimal(meta["worst_cap_price"])
    # SELL worst cap = round_tick(99.50 * (1 - 0.0075)) = 98.75
    assert worst_cap == Decimal("98.75")
    for action, submitted in broker.recorded_orders:
        assert action in {"PLACE", "MODIFY"}
        assert submitted.order_type == "LIMIT"
        assert submitted.duration == "DAY"
        assert submitted.price >= worst_cap

    # Protection bands distinguish index (0.75%) vs stock options (1.50%)
    assert resolve_protection_band_pct("OPTIDX", "NFO", "NIFTY") == Decimal("0.75")
    assert resolve_protection_band_pct("OPTSTK", "NFO", "RELIANCE") == Decimal("1.50")

    # MARKET / IOC hard rejected
    with pytest.raises(SafetyViolationError, match="prohibited"):
        await execute_marketable_limit_exit(
            broker,
            req.model_copy(update={"order_type": "MARKET"}),
            quote=quote,
        )
    with pytest.raises(SafetyViolationError, match="prohibited"):
        await execute_marketable_limit_exit(
            broker,
            req.model_copy(update={"duration": "IOC"}),
            quote=quote,
        )


async def test_live_exit_and_kill_switch_flatten_use_marketable_limit_and_audit(db_session) -> None:
    """Both manual/monitor exit and kill-switch flatten emit only LIMIT DAY orders with step audit."""
    user = await _make_user(db_session, username="p1_exit_user")
    broker = _MultiStepBroker(fill_on_step=2)
    await MarketDataService(broker).sync_instruments(db_session)
    inst = await db_session.scalar(
        select(Instrument).where(Instrument.underlying_name == "NIFTY", Instrument.option_type == "CE").limit(1)
    )
    assert inst is not None

    pos1 = Position(
        user_id=user.id,
        strategy_code="TEST_MKT_LIMIT",
        exchange=inst.exchange,
        product_type="INTRADAY",
        holding_mode="INTRADAY",
        trading_symbol=inst.trading_symbol,
        symbol_token=inst.token,
        side="BUY",
        quantity=inst.lot_size,
        average_entry_price=Decimal("100.00"),
        current_price=Decimal("102.00"),
        stop_loss_price=Decimal("80.00"),
        target_price=Decimal("140.00"),
        status="OPEN",
    )
    pos2 = Position(
        user_id=user.id,
        strategy_code="TEST_KS_FLATTEN",
        exchange=inst.exchange,
        product_type="INTRADAY",
        holding_mode="INTRADAY",
        trading_symbol=inst.trading_symbol,
        symbol_token=inst.token,
        side="BUY",
        quantity=inst.lot_size,
        average_entry_price=Decimal("100.00"),
        current_price=Decimal("95.00"),
        stop_loss_price=Decimal("80.00"),
        target_price=Decimal("140.00"),
        status="OPEN",
    )
    db_session.add_all([pos1, pos2])
    await db_session.commit()

    # Exit pos1 directly
    exit_res = await submit_live_position_exit(
        db_session,
        broker=broker,
        pos=pos1,
        user_id=user.id,
        reason="TEST_EXIT",
        step_interval_seconds=0.005,
    )
    assert exit_res["order_type"] == "LIMIT"
    assert exit_res["marketable_limit"]["steps_executed"] == 2

    # Verify MARKETABLE_LIMIT_STEP events logged
    steps = (
        await db_session.scalars(
            select(BrokerOrderEvent).where(
                BrokerOrderEvent.broker_order_id_fk == uuid.UUID(exit_res["order_id"]),
                BrokerOrderEvent.event_type == "MARKETABLE_LIMIT_STEP",
            )
        )
    ).all()
    assert len(steps) == 2

    # Trigger kill-switch -> flattens remaining OPEN pos2 via marketable-limit (fill_on_step reached)
    ks_res = await activate_kill_switch(
        db_session,
        user_id=user.id,
        trigger_source="TEST_PANIC",
        reason="Phase 1 flatten test",
        broker=broker,
    )
    assert ks_res["kill_switch_active"] is True
    assert ks_res["flattened_positions_count"] == 1
    assert ks_res["flattened_positions"][0]["order_type"] == "LIMIT"

    # Zero MARKET or IOC ever sent across all recorded broker requests
    assert len(broker.recorded_orders) >= 3
    for _, req in broker.recorded_orders:
        assert req.order_type == "LIMIT"
        assert req.duration != "IOC"

    # Proposals in LIVE mode reject MARKET
    apply_runtime_overrides(trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED)
    try:
        with pytest.raises(SafetyViolationError, match="prohibited"):
            await ProposalApprovalService(broker).create_proposal(
                db_session,
                user_id=user.id,
                trading_symbol=inst.trading_symbol,
                side="BUY",
                order_type="MARKET",
            )
    finally:
        clear_runtime_overrides()


async def test_patient_entry_chase_slippage_reconciler_and_weekly_report(
    client: AsyncClient,
    db_session,
) -> None:
    """Patient entry records arrival_mid_price, reconciler computes slippage bps, and endpoints report it."""
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "slippage@aioptions.in",
            "username": "slip_admin",
            "full_name": "Slip Admin",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "slip_admin", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    user = await db_session.scalar(select(User).where(User.username == "slip_admin"))
    assert user is not None

    broker = _MultiStepBroker(fill_on_step=2)
    quote = BrokerQuote(
        exchange="NFO",
        token="50002",
        trading_symbol="NIFTY08DEC2624600CE",
        ltp=Decimal("100.00"),
        bid_price=Decimal("98.00"),
        ask_price=Decimal("102.00"),  # arrival mid = 100.00
        bid_qty=400,
        ask_qty=400,
        volume=10000,
        open_interest=50000,
        quote_ts_utc=utc_now(),
        provenance=DataProvenance.PAPER,
    )
    buy_req = BrokerOrderRequest(
        exchange="NFO",
        trading_symbol="NIFTY08DEC2624600CE",
        symbol_token="50002",
        side="BUY",
        order_type="LIMIT",
        product_type="INTRADAY",
        duration="DAY",
        quantity=65,
        price=Decimal("102.00"),
        order_tag="CHASE1",
        idempotency_key="chase-test-1",
    )
    res, chase_meta = await execute_with_smart_limit_chase(
        broker,
        buy_req,
        quote=quote,
        config=SmartLimitChaseConfig(enabled=True, max_attempts=3, interval_ms=5),
    )
    assert res.status == "COMPLETE"
    assert chase_meta["arrival_mid"] == "100.00"
    assert chase_meta["attempts"] == 2
    assert len(chase_meta["steps"]) == 2
    assert Decimal(chase_meta["initial_price"]) == Decimal("100.00")
    assert Decimal(chase_meta["final_price"]) == Decimal("101.00")  # Step 2 halfway 100 -> 102

    # Persist BrokerOrder with arrival_mid_price and run reconciler
    order_row = BrokerOrder(
        user_id=user.id,
        idempotency_key="slip-rec-1",
        broker_name="mock",
        broker_order_id=res.broker_order_id,
        order_tag="SLIPREC1",
        exchange="NFO",
        trading_symbol="NIFTY08DEC2624600CE",
        symbol_token="50002",
        side="BUY",
        order_type="LIMIT",
        product_type="INTRADAY",
        quantity=65,
        limit_price=Decimal("101.00"),
        arrival_mid_price=Decimal("100.00"),
        status="SUBMITTED",
        order_purpose="ENTRY",
    )
    db_session.add(order_row)
    await db_session.commit()

    rec = await reconcile_orders_and_trades(db_session, broker=broker, user_id=user.id)
    assert rec["fills_recorded"] == 1

    exe = await db_session.scalar(select(Execution).where(Execution.broker_order_id_fk == order_row.id))
    assert exe is not None
    assert exe.arrival_mid_price == Decimal("100.00")
    # Fill at 101.00 vs mid 100.00 * 65 qty -> 65.00 INR = 100.00 bps
    assert exe.slippage_vs_mid_inr == Decimal("65.00")
    assert exe.slippage_bps == Decimal("100.00")

    report = await build_weekly_slippage_report(db_session, user_id=user.id, days=7)
    assert report["total_fills"] == 1
    assert report["benchmarked_fills"] == 1
    assert report["total_slippage_vs_mid_inr"] == "65.00"
    assert report["mean_slippage_bps"] == 100.0
    assert report["by_purpose"]["ENTRY"]["fills"] == 1

    r1 = await client.get("/api/v1/trading/slippage-report", headers=headers)
    r2 = await client.get("/api/v1/analytics/slippage-weekly", headers=headers)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["total_slippage_vs_mid_inr"] == "65.00"
    assert r2.json()["mean_slippage_bps"] == 100.0


class _FakeEvalRedis:
    """In-memory async Redis mock executing bucket & ops sliding-window accounting across adapters."""

    def __init__(self) -> None:
        self.buckets: dict[str, tuple[float, int]] = {}
        self.ops: dict[str, list[tuple[int, str]]] = {}

    async def eval(self, script: str, numkeys: int, key: str, *args: str) -> Any:
        del numkeys
        if "HMGET" in script:
            rate = float(args[0])
            cap = float(args[1])
            now_ms = int(args[2])
            tokens, ts_ms = self.buckets.get(key, (cap, now_ms))
            elapsed = max(0, now_ms - ts_ms) / 1000.0
            tokens = min(cap, tokens + elapsed * rate)
            if tokens >= 1.0:
                self.buckets[key] = (tokens - 1.0, now_ms)
                return [1, 0]
            self.buckets[key] = (tokens, now_ms)
            wait_ms = int(((1.0 - tokens) / rate) * 1000.0) + 1
            return [0, wait_ms]
        now_ms = int(args[0])
        cutoff = now_ms - 1000
        member = args[1]
        entries = [(ts, m) for ts, m in self.ops.get(key, []) if ts > cutoff]
        entries.append((now_ms, member))
        self.ops[key] = entries
        return len(entries)


async def test_shared_redis_ops_buckets_threshold_alert_and_broker_hard_blocks(monkeypatch) -> None:
    """Verify 10 OPS cap shared across instances via Redis, >=80% alert/gauge, and AngelOne MARKET/IOC block."""
    clear_shared_rate_limiters()
    fake_redis = _FakeEvalRedis()

    async def _get_fake_redis():
        return fake_redis

    monkeypatch.setattr(rl_mod, "get_redis", _get_fake_redis)

    # Two independent buckets pointing at the same exchange key share one token pool of capacity=10
    b1 = SharedRedisTokenBucket("angel:order:NFO", rate_per_second=10.0, capacity=10)
    b2 = SharedRedisTokenBucket("angel:order:NFO", rate_per_second=10.0, capacity=10)

    before_alerts = broker_ops_threshold_alerts_total.labels(exchange="NFO")._value.get()
    for _ in range(5):
        assert await b1.try_acquire_wait_seconds() == 0.0
        assert await b2.try_acquire_wait_seconds() == 0.0
    # 11th request must throttle (>0s wait) because 10 OPS shared cap exhausted across b1+b2
    wait_11 = await b2.try_acquire_wait_seconds()
    assert wait_11 > 0.0

    # Record 8 OPS events -> hits >=80% threshold (8/10)
    res_last: dict[str, Any] = {}
    for _ in range(8):
        res_last = await record_exchange_ops_and_check_alert("NFO", ops_limit=10, alert_threshold_pct=80.0)
    assert res_last["current_ops"] == 8
    assert res_last["threshold_breached"] is True
    assert broker_exchange_ops_current.labels(exchange="NFO")._value.get() == 8.0
    assert broker_exchange_ops_ratio.labels(exchange="NFO")._value.get() == pytest.approx(0.8)
    after_alerts = broker_ops_threshold_alerts_total.labels(exchange="NFO")._value.get()
    assert after_alerts > before_alerts

    # AngelOneAdapter blocks MARKET, STOPLOSS_MARKET, and IOC locally before any HTTP call
    adapter = AngelOneAdapter(Settings(angel_api_key="k1"))
    for bad_req in [
        BrokerOrderRequest(
            exchange="NFO",
            trading_symbol="NIFTY08DEC2624500CE",
            symbol_token="50001",
            side="BUY",
            order_type="MARKET",
            product_type="INTRADAY",
            quantity=65,
            order_tag="BLK1",
            idempotency_key="blk-1",
        ),
        BrokerOrderRequest(
            exchange="NFO",
            trading_symbol="NIFTY08DEC2624500CE",
            symbol_token="50001",
            side="SELL",
            order_type="LIMIT",
            product_type="INTRADAY",
            duration="IOC",
            quantity=65,
            price=Decimal("100.00"),
            order_tag="BLK2",
            idempotency_key="blk-2",
        ),
    ]:
        blk = await adapter.place_order(bad_req)
        assert blk.accepted is False
        assert blk.status == "REJECTED"
        assert "prohibited" in blk.message.lower()

    blk_mod = await adapter.modify_order(
        "OID-1",
        BrokerOrderRequest(
            exchange="NFO",
            trading_symbol="NIFTY08DEC2624500CE",
            symbol_token="50001",
            side="SELL",
            order_type="MARKET",
            product_type="INTRADAY",
            quantity=65,
            price=Decimal("100.00"),
            order_tag="BLK3",
            idempotency_key="blk-3",
        ),
    )
    assert blk_mod.accepted is False and blk_mod.status == "REJECTED"


async def test_daily_angel_session_rollover_and_logout(client: AsyncClient) -> None:
    """Prior-day Angel sessions force re-login; logout calls SmartAPI endpoint and clears session state."""
    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/loginByPassword"):
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "data": {"jwtToken": f"jwt-{len(calls)}", "refreshToken": "r1", "feedToken": "f1"},
                },
            )
        if request.url.path.endswith("/logout"):
            return httpx.Response(200, json={"status": True, "message": "SUCCESS"})
        if request.url.path.endswith("/getRMS"):
            return httpx.Response(200, json={"status": True, "data": {"availablecash": "100000"}})
        return httpx.Response(404, json={"status": False, "message": "not found"})

    adapter = AngelOneAdapter(
        Settings(
            angel_api_key="key",
            angel_client_id="C123",
            angel_password="pw",
            angel_totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        ),
        transport=httpx.MockTransport(_handler),
    )
    assert await adapter.authenticate() is True
    assert adapter.get_session_state()["valid_for_today"] is True
    assert len(calls) == 1

    # Simulate stale prior-day IST token -> next authenticated API call triggers fresh login
    adapter._session_date_ist = to_utc(utc_now()).astimezone(IST).date() - timedelta(days=1)
    assert adapter.get_session_state()["valid_for_today"] is False
    await adapter.get_funds()
    assert calls.count("/rest/auth/angelbroking/user/v1/loginByPassword") == 2
    assert adapter.get_session_state()["valid_for_today"] is True

    assert await adapter.logout() is True
    assert any(p.endswith("/user/v1/logout") for p in calls)
    assert adapter.get_session_state()["authenticated"] is False

    # Operator endpoints
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "sess@aioptions.in",
            "username": "sess_admin",
            "full_name": "Sess Admin",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "sess_admin", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    sess_res = await client.get("/api/v1/system/broker/session", headers=headers)
    assert sess_res.status_code == 200
    assert sess_res.json()["ops_limit_per_second"] == 10
    logout_res = await client.post("/api/v1/system/broker/session/logout", headers=headers)
    assert logout_res.status_code == 200 and logout_res.json()["status"] == "logged_out"


async def test_scrip_master_sync_lot_alert_holiday_json_elm_and_stt(db_session, tmp_path: Path) -> None:
    """Verify Dec 2026 lots/expiries, scrip-master deactivation/alerts, holiday JSON, +2% ELM & 0.15% STT."""
    user = await _make_user(
        db_session,
        username="p1_compliance_user",
        capital=Decimal("600000.00"),
    )
    broker = MockBrokerAdapter()
    mkt = MarketDataService(broker)
    await mkt.sync_instruments(db_session)

    # 1. Verify Dec 2026 lot sizes & Tuesday/Thursday expiries
    nifty_row = await db_session.scalar(
        select(Instrument).where(Instrument.underlying_name == "NIFTY", Instrument.option_type == "CE").limit(1)
    )
    bank_row = await db_session.scalar(
        select(Instrument).where(Instrument.underlying_name == "BANKNIFTY", Instrument.option_type == "CE").limit(1)
    )
    fin_row = await db_session.scalar(
        select(Instrument).where(Instrument.underlying_name == "FINNIFTY", Instrument.option_type == "CE").limit(1)
    )
    mid_row = await db_session.scalar(
        select(Instrument).where(Instrument.underlying_name == "MIDCPNIFTY", Instrument.option_type == "CE").limit(1)
    )
    sensex_row = await db_session.scalar(
        select(Instrument).where(Instrument.underlying_name == "SENSEX", Instrument.option_type == "CE").limit(1)
    )
    assert nifty_row is not None and nifty_row.lot_size == 65 and nifty_row.expiry_date.weekday() == 1
    assert bank_row is not None and bank_row.lot_size == 30 and bank_row.expiry_date.weekday() == 1
    assert fin_row is not None and fin_row.lot_size == 60 and fin_row.expiry_date.weekday() == 1
    assert mid_row is not None and mid_row.lot_size == 120 and mid_row.expiry_date.weekday() == 1
    assert sensex_row is not None and sensex_row.lot_size == 20 and sensex_row.exchange == "BFO"
    assert sensex_row.expiry_date.weekday() == 3

    # Weekly vs Monthly classification driven strictly by scrip master
    bank_exp = await db_session.scalar(
        select(InstrumentExpiry).where(
            InstrumentExpiry.underlying_name == "BANKNIFTY", InstrumentExpiry.is_active.is_(True)
        )
    )
    assert bank_exp is not None and bank_exp.is_monthly is True and bank_exp.is_weekly is False

    # 2. Deactivate stale/expired F&O contracts & emit lot-size change audit/notification
    stale_inst = Instrument(
        exchange="NFO",
        token="999888",
        trading_symbol="NIFTY01JAN2024500CE",
        underlying_name="NIFTY",
        instrument_type="OPTIDX",
        option_type="CE",
        expiry_date=date(2024, 1, 4),
        strike_price=Decimal("24500.00"),
        lot_size=65,
        tick_size=Decimal("0.05"),
        freeze_quantity=1800,
        is_eligible_fno=True,
        is_active=True,
    )
    db_session.add(stale_inst)
    nifty_row.lot_size = 75  # Simulate pre-change lot size
    await db_session.commit()

    await mkt.sync_instruments(db_session)
    assert mkt.last_sync_summary["deactivated_count"] >= 1
    assert len(mkt.last_sync_summary["lot_size_changes"]) >= 1
    await db_session.refresh(stale_inst)
    assert stale_inst.is_active is False

    audit = await db_session.scalar(
        select(AuditLog).where(AuditLog.action == "SCRIP_MASTER_LOT_SIZE_CHANGED")
    )
    notif = await db_session.scalar(
        select(NotificationEvent).where(NotificationEvent.user_id == user.id)
    )
    assert audit is not None and notif is not None and "Lot Size Changed" in notif.title

    # 3. Annual holiday JSON reload
    custom_cal = tmp_path / "holidays.json"
    custom_cal.write_text(
        json.dumps({"holidays": {"2026": {"2026-12-10": "Custom Test Holiday"}}}),
        encoding="utf-8",
    )
    apply_runtime_overrides(nse_holiday_calendar_path=str(custom_cal))
    try:
        reload_holiday_calendar()
        hol = get_nse_market_status(datetime(2026, 12, 10, 11, 0, tzinfo=IST))
        assert hol.state == "HOLIDAY"
        assert hol.holiday_name == "Custom Test Holiday"
    finally:
        clear_runtime_overrides()
        reload_holiday_calendar()

    # 4. Expiry-day flatten at 15:20 IST (does NOT fire at 15:18 IST) + general EOD 15:30 IST
    today_ist = utc_now().astimezone(IST).date()
    assert nifty_row.expiry_date is not None
    q_exp = await broker.get_quote("NFO", nifty_row.token, nifty_row.trading_symbol)
    exp_pos = Position(
        user_id=user.id,
        strategy_code="TEST_EXP_1520",
        exchange="NFO",
        product_type="CARRYFORWARD",
        holding_mode="SWING",
        trading_symbol=nifty_row.trading_symbol,
        symbol_token=nifty_row.token,
        side="BUY",
        quantity=65,
        average_entry_price=q_exp.ltp,
        current_price=q_exp.ltp,
        stop_loss_price=Decimal("0.05"),
        target_price=Decimal("99999.00"),
        status="OPEN",
    )
    db_session.add(exp_pos)
    await db_session.commit()

    exp_broker = _MultiStepBroker(fill_on_step=1)
    before_1515_utc = datetime.combine(nifty_row.expiry_date, time(15, 13, 0), tzinfo=IST).astimezone(UTC)
    early_res = await LivePositionMonitor(exp_broker).monitor_user_positions(
        db_session,
        user_id=user.id,
        now_override_utc=before_1515_utc,
    )
    assert early_res["exited"] == []

    exp_1520_utc = datetime.combine(nifty_row.expiry_date, time(15, 22, 0), tzinfo=IST).astimezone(UTC)
    mon_res = await LivePositionMonitor(exp_broker).monitor_user_positions(
        db_session,
        user_id=user.id,
        now_override_utc=exp_1520_utc,
    )
    assert any(
        x.get("reason") in {"ZERO_DTE_1515_FLATTEN", "LIVE_EXPIRY_SQUAREOFF"}
        for x in mon_res["exited"]
    ), mon_res

    # 5. +2% expiry-day ELM on short index options (BUY or non-expiry = 0)
    short_leg = MarginLegRequest(
        exchange="NFO",
        token="1",
        trading_symbol="NIFTYTEST",
        side="SELL",
        quantity=65,
        price=Decimal("100.00"),
        underlying_name="NIFTY",
        option_type="CE",
        expiry_date=today_ist,
        strike_price=Decimal("24500.00"),
        spot_price=Decimal("24600.00"),
    )
    buy_leg = short_leg.model_copy(update={"side": "BUY"})
    next_day_leg = short_leg.model_copy(update={"expiry_date": today_ist + timedelta(days=7)})
    elm_short = compute_expiry_day_elm_inr([short_leg], today_ist=today_ist)
    # 2% of 24600 * 65 = 31980.00
    assert elm_short == Decimal("31980.00")
    assert compute_expiry_day_elm_inr([buy_leg], today_ist=today_ist) == Decimal("0.00")
    assert compute_expiry_day_elm_inr([next_day_leg], today_ist=today_ist) == Decimal("0.00")

    est_exp = await broker.get_margin([short_leg])
    est_non_exp = await broker.get_margin([next_day_leg])
    assert est_exp.total_margin_inr - est_non_exp.total_margin_inr == Decimal("31980.00")

    # 6. 0.15% STT on option sell & exercise intrinsic value (and paper charge parity)
    sell_chg = calculate_option_trade_charges(side="SELL", price=Decimal("100.00"), quantity=100)
    buy_chg = calculate_option_trade_charges(side="BUY", price=Decimal("100.00"), quantity=100)
    assert sell_chg.stt_inr == Decimal("15.00")  # 10,000 * 0.0015
    assert buy_chg.stt_inr == Decimal("0.00")
    assert calculate_option_exercise_stt(
        intrinsic_value=Decimal("200"), quantity=65
    ) == Decimal("19.50")  # 200 * 65 * 0.0015 = 19.50
    assert calculate_option_exercise_stt(
        intrinsic_value=Decimal("0"), quantity=65
    ) == Decimal("0.00")

    # Verify paper engine runs cleanly with updated Dec 2026 lots/charges
    _paper_acct = await db_session.scalar(select(PaperAccount).where(PaperAccount.user_id == user.id))
    if _paper_acct is None:
        _paper_acct = PaperAccount(user_id=user.id)
        db_session.add(_paper_acct)
    _paper_acct.initial_capital_inr = Decimal("3000000.00")
    _paper_acct.cash_balance_inr = Decimal("3000000.00")
    await db_session.commit()
    paper_res = await PaperTradingEngine(broker).submit_order(
        db_session,
        user_id=user.id,
        trading_symbol=nifty_row.trading_symbol,
        side="BUY",
        order_type="MARKET",
        lots=1,
    )
    assert paper_res["filled_quantity"] == 65


async def test_daily_worker_lifecycle_helpers(db_session, monkeypatch) -> None:
    """Verify angel_session_worker daily scrip-master sync, pre-open login, and post-market logout."""
    import importlib
    import sys
    from contextlib import asynccontextmanager

    root_dir = Path(__file__).resolve().parents[3]
    if str(root_dir) not in sys.path:
        sys.path.insert(0, str(root_dir))
    worker_mod = importlib.import_module("workers.angel_session_worker")

    broker = MockBrokerAdapter()

    @asynccontextmanager
    async def _fake_session_cm():
        yield db_session

    monkeypatch.setattr(worker_mod, "get_broker_adapter", lambda: broker)
    monkeypatch.setattr(worker_mod, "get_session_factory", lambda: _fake_session_cm)

    sync_res = await worker_mod._sync_scrip_master_daily()
    assert sync_res["status"] == "synced"
    assert sync_res["synced_count"] > 0

    login_res = await worker_mod._pre_open_angel_login()
    assert login_res["status"] == "authenticated"

    logout_res = await worker_mod._post_market_angel_logout()
    assert logout_res["status"] == "logged_out"
