"""Phase 0 Security & Safety Core regression tests (C1-C14, H8-H11)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal

import pyotp
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.testclient import TestClient

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import (
    BrokerOrderRequest,
    BrokerOrderResult,
    BrokerPositionItem,
    MarginEstimate,
    MarginLegRequest,
)
from app.compliance.service import REQUIRED_COMPLIANCE_CHECKS, attest_compliance_check
from app.core.config import DataProvenance, TradingMode, apply_runtime_overrides, clear_runtime_overrides, get_settings
from app.core.exceptions import AuthorizationError, BrokerError, ConflictError, SafetyViolationError, ValidationError
from app.core.locks import acquire_position_lock, clear_local_locks, try_acquire_lease
from app.core.security import CryptoVault, JWTManager, hash_password
from app.core.time_utils import utc_now
from app.database.session import get_db_session
from app.equity_delivery.service import EquityDeliveryService
from app.execution.approval_service import (
    ProposalApprovalService,
    compute_proposal_binding_hash,
    execution_snapshot_subset,
)
from app.execution.live_executor import LiveOrderExecutor
from app.execution.live_monitor import LivePositionMonitor
from app.execution.reconciler import reconcile_broker_positions, reconcile_orders_and_trades, reconcile_startup_state
from app.main import create_app
from app.market_data.ingestion.streamer import live_streamer
from app.models.equity_delivery import DeliveryPosition, DeliverySignal
from app.models.market import Instrument
from app.models.paper import PaperAccount
from app.models.risk import RiskEvent, RiskProfile
from app.models.trading import BrokerOrder, BrokerOrderEvent, ExecutionIdempotencyClaim, Position, TradeProposal
from app.models.user import EncryptedBrokerCredential, User, UserSession
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import activate_kill_switch, get_or_create_risk_profile


class _ConfirmedMockBroker(MockBrokerAdapter):
    """Mock broker whose margin estimate reports CONFIRMED for LIVE_APPROVAL_REQUIRED tests."""

    def __init__(self, initial_cash_inr: Decimal = Decimal("500000.00")) -> None:
        super().__init__(initial_cash_inr=initial_cash_inr)
        self.place_order_calls = 0

    async def get_margin(self, legs: list[MarginLegRequest]) -> MarginEstimate:
        est = await super().get_margin(legs)
        return MarginEstimate(
            total_margin_inr=est.total_margin_inr,
            span_margin_inr=est.span_margin_inr,
            exposure_margin_inr=est.exposure_margin_inr,
            is_estimated=False,
            provenance=DataProvenance.LIVE,
        )

    async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
        self.place_order_calls += 1
        return await super().place_order(order)


async def _create_live_ready_user(
    db_session, *, username: str, email: str, capital: Decimal = Decimal("500000.00")
) -> User:
    user = User(
        email=email,
        username=username,
        full_name=username,
        password_hash=hash_password("StrongPassword#2026"),
        role="ADMIN",
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()
    profile = RiskProfile(
        user_id=user.id,
        capital_inr=capital,
        risk_per_trade_pct=Decimal("2.00"),
        max_risk_per_trade_pct=Decimal("2.00"),
        intraday_risk_pct=Decimal("2.00"),
        swing_risk_pct=Decimal("2.00"),
        daily_loss_limit_pct=Decimal("10.00"),
        weekly_loss_limit_pct=Decimal("20.00"),
        max_simultaneous_positions=4,
        max_open_exposure_pct=Decimal("90.00"),
        allow_naked_short=True,
    )
    db_session.add(profile)
    _existing_cred = await db_session.scalar(
        select(EncryptedBrokerCredential).where(
            EncryptedBrokerCredential.user_id == user.id,
            EncryptedBrokerCredential.broker_name == "angel_one",
        )
    )
    if _existing_cred is None:
        db_session.add(
            EncryptedBrokerCredential(
                user_id=user.id,
                broker_name="angel_one",
                encrypted_payload=CryptoVault(get_settings().encryption_master_key).encrypt_dict(
                    {"api_key": "k", "client_id": "A1", "password": "p", "totp_secret": "JBSWY3DPEHPK3PXP"},
                    aad=f"{user.id}:angel_one",
                ),
                static_ip_registered="203.0.113.10",
                is_active=True,
            )
        )
        await db_session.flush()
    for code, _label in REQUIRED_COMPLIANCE_CHECKS:
        await attest_compliance_check(
            db_session,
            user_id=user.id,
            check_code=code,
            is_satisfied=True,
            evidence_note="verified-in-test",
        )
    await db_session.commit()
    return user


async def _bootstrap_mfa_user(client: AsyncClient, *, username: str, email: str) -> tuple[dict[str, str], str]:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": email,
            "username": username,
            "full_name": username,
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": username, "password": "StrongPassword#2026"},
    )
    assert login.status_code == 200
    raw_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    setup = await client.post("/api/v1/auth/mfa/setup", headers=raw_headers, json={})
    assert setup.status_code == 200
    secret = setup.json()["secret"]
    ver = await client.post(
        "/api/v1/auth/mfa/verify",
        headers=raw_headers,
        json={"code": pyotp.TOTP(secret).now()},
    )
    assert ver.status_code == 200
    mfa_login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": username, "password": "StrongPassword#2026", "mfa_code": pyotp.TOTP(secret).now()},
    )
    assert mfa_login.status_code == 200
    return {"Authorization": f"Bearer {mfa_login.json()['access_token']}"}, secret


async def test_c1_cnc_live_execution_no_fabricated_fills_and_reconciler_isolation(db_session, monkeypatch) -> None:
    """C1: CNC LIVE defaults disabled, uses risk/compliance/margin, never fabricates fills or options Position."""
    broker = _ConfirmedMockBroker(initial_cash_inr=Decimal("500000.00"))
    monkeypatch.setattr(
        "app.equity_delivery.service.get_nse_market_status", lambda: type("S", (), {"is_open": True})()
    )
    user = await _create_live_ready_user(db_session, username="cnc_live", email="cnc_live@aioptions.in")
    svc = EquityDeliveryService(broker)
    await svc.market_svc.sync_instruments(db_session)

    profile = await get_or_create_risk_profile(db_session, user.id)
    profile.max_simultaneous_positions = 2
    await db_session.commit()

    sig = DeliverySignal(
        user_id=user.id,
        symbol="RELIANCE",
        trading_symbol="RELIANCE-EQ",
        exchange="NSE",
        symbol_token="2885",
        sector="Energy",
        horizon="SWING",
        ai_score=Decimal("88.00"),
        conviction="HIGH",
        entry_price=Decimal("1310.00"),
        stop_loss=Decimal("1250.00"),
        target_1=Decimal("1430.00"),
        target_2=Decimal("1520.00"),
        atr_14=Decimal("22.00"),
        suggested_qty=5,
        status="PENDING",
    )
    db_session.add(sig)
    await db_session.commit()

    try:
        # 1. Default equity_delivery_live_enabled=False blocks CNC LIVE even if LIVE_APPROVAL_REQUIRED
        apply_runtime_overrides(
            trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
            live_execution_enabled=True,
            equity_delivery_live_enabled=False,
            broker_adapter="angel_one",
            angel_static_ip="203.0.113.10",
            ladder_enforce_live_gate=False,
            strategy_enforce_promotion_gate=False,
        )
        with pytest.raises(AuthorizationError, match="EQUITY_DELIVERY_LIVE_ENABLED"):
            await svc.approve_signal(db_session, user_id=user.id, signal_id=sig.id, mode="LIVE")

        # 2. Enabling CNC LIVE executes via compliance + risk + confirmed margin with PENDING_FILL (no fake fill)
        apply_runtime_overrides(equity_delivery_live_enabled=True)
        res = await svc.approve_signal(
            db_session,
            user_id=user.id,
            signal_id=sig.id,
            mode="LIVE",
            qty_override=999,
        )
        assert res["status"] == "PENDING_FILL"
        assert res["qty"] == 0  # Fill NOT fabricated before reconciliation
        assert res["initial_qty"] <= 5  # qty_override capped at signal suggested_qty

        bo = await db_session.scalar(select(BrokerOrder).where(BrokerOrder.user_id == user.id))
        assert bo is not None
        assert bo.product_type == "DELIVERY"
        assert bo.status == "PENDING_FILL"
        assert bo.filled_quantity == 0
        assert len((await db_session.scalars(select(Position).where(Position.user_id == user.id))).all()) == 0

        # 3. Reconciler opens DeliveryPosition cleanly and NEVER creates F&O Position from DELIVERY fills
        rec = await reconcile_orders_and_trades(db_session, broker=broker, user_id=user.id)
        assert rec["fills_recorded"] == 1

        del_pos = await db_session.scalar(select(DeliveryPosition).where(DeliveryPosition.signal_id == sig.id))
        assert del_pos is not None
        assert del_pos.status == "OPEN"
        assert del_pos.qty == del_pos.initial_qty
        assert len((await db_session.scalars(select(Position).where(Position.user_id == user.id))).all()) == 0

        # 4. Enforce profile.max_simultaneous_positions=2 cap (no hardcoded max(..., 12) defeat)
        for i in range(2):
            extra_sig = DeliverySignal(
                user_id=user.id,
                symbol="TCS" if i == 0 else "INFY",
                trading_symbol="TCS-EQ" if i == 0 else "INFY-EQ",
                exchange="NSE",
                symbol_token="11536" if i == 0 else "1594",
                sector="IT" if i == 0 else "Tech",
                horizon="SWING",
                ai_score=Decimal("82.00"),
                conviction="MEDIUM",
                entry_price=Decimal("4150.00"),
                stop_loss=Decimal("3950.00"),
                target_1=Decimal("4450.00"),
                target_2=Decimal("4700.00"),
                suggested_qty=1,
                status="PENDING",
            )
            db_session.add(extra_sig)
            await db_session.commit()
            if i == 0:
                await svc.approve_signal(db_session, user_id=user.id, signal_id=extra_sig.id, mode="PAPER")
            else:
                with pytest.raises(ValidationError, match="Maximum open Equity Delivery"):
                    await svc.approve_signal(db_session, user_id=user.id, signal_id=extra_sig.id, mode="PAPER")
    finally:
        clear_runtime_overrides()


async def test_c2_atomic_approval_claim_replay_and_compliance_release(db_session) -> None:
    """C2: Server-derived idempotency & CAS claim block replay; failed compliance releases claim."""
    broker = _ConfirmedMockBroker(initial_cash_inr=Decimal("5000000.00"))
    user = await _create_live_ready_user(db_session, username="c2_user", email="c2@aioptions.in")
    svc = ProposalApprovalService(broker)
    await svc.market_svc.sync_instruments(db_session)
    # Use the farthest available weekly expiry (>=8 DTE) so pre-expiry theta spikes don't trip R18 on Mondays.
    inst = await db_session.scalar(
        select(Instrument)
        .where(Instrument.underlying_name == "NIFTY", Instrument.option_type == "CE")
        .order_by(Instrument.expiry_date.desc())
        .limit(1)
    )
    assert inst is not None

    try:
        apply_runtime_overrides(
            trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
            live_execution_enabled=True,
            broker_adapter="angel_one",
            angel_static_ip="203.0.113.10",
            strategy_enforce_promotion_gate=False,
            ladder_enforce_live_gate=False,
        )
        prop = await svc.create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=inst.trading_symbol,
            side="BUY",
            analysis_snapshot={"expected_value_inr": "5000.00"},
        )
        approval = await svc.approve_proposal(db_session, user_id=user.id, proposal_id=prop.id)
        uid = user.id
        prop_id = prop.id
        approval_id = approval.id
        executor = LiveOrderExecutor(broker)

        # Compliance failure must release claim back to APPROVED so user can re-run later
        await attest_compliance_check(
            db_session,
            user_id=uid,
            check_code=REQUIRED_COMPLIANCE_CHECKS[0][0],
            is_satisfied=False,
            evidence_note="temporarily lapsed",
        )
        await db_session.commit()
        with pytest.raises(SafetyViolationError, match="COMPLIANCE|compliance"):
            await executor.execute_approved_proposal(
                db_session,
                user_id=uid,
                proposal_id=prop_id,
                approval_id=approval_id,
                idempotency_key="client-attempt-1",
            )
        db_session.expire_all()
        reloaded = await db_session.get(TradeProposal, prop_id)
        assert reloaded is not None and reloaded.status == "APPROVED"
        claim = await db_session.scalar(
            select(ExecutionIdempotencyClaim).where(
                ExecutionIdempotencyClaim.idempotency_key == f"approval-{approval_id}"
            )
        )
        assert claim is None

        # Re-attest compliance, execute once, then replay with distinct client keys -> 1 broker order total
        await attest_compliance_check(
            db_session,
            user_id=uid,
            check_code=REQUIRED_COMPLIANCE_CHECKS[0][0],
            is_satisfied=True,
            evidence_note="restored",
        )
        await db_session.commit()
        exec_ok = await executor.execute_approved_proposal(
            db_session,
            user_id=uid,
            proposal_id=prop_id,
            approval_id=approval_id,
            idempotency_key="forged-client-key-1",
        )
        assert exec_ok["status"] == "COMPLETE"
        assert broker.place_order_calls == 1

        with pytest.raises(ConflictError):
            await executor.execute_approved_proposal(
                db_session,
                user_id=uid,
                proposal_id=prop_id,
                approval_id=approval_id,
                idempotency_key="completely-different-forged-key-2",
            )
        assert broker.place_order_calls == 1
        orders = (await db_session.scalars(select(BrokerOrder).where(BrokerOrder.proposal_id == prop_id))).all()
        assert len(orders) == 1
        assert orders[0].idempotency_key == f"approval-{approval_id}"
    finally:
        clear_runtime_overrides()


async def test_c3_crash_after_broker_accept_recovered_by_tag_startup_reconciliation(db_session) -> None:
    """C3: Process crash after broker acceptance leaves PENDING_SUBMIT row recovered by tag without duplicate submit."""

    class _CrashAfterAcceptBroker(_ConfirmedMockBroker):
        def __init__(self) -> None:
            super().__init__()
            self._crashed_once = False

        async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
            res = await super().place_order(order)
            if not self._crashed_once:
                self._crashed_once = True
                raise asyncio.CancelledError("simulated hard crash before final DB update")
            return res

    broker = _CrashAfterAcceptBroker()
    broker._cash_inr = Decimal("5000000.00")
    user = await _create_live_ready_user(db_session, username="c3_user", email="c3@aioptions.in")
    svc = ProposalApprovalService(broker)
    await svc.market_svc.sync_instruments(db_session)
    # Use the farthest available weekly expiry (>=8 DTE) so pre-expiry theta spikes don't trip R18 on Mondays.
    inst = await db_session.scalar(
        select(Instrument)
        .where(Instrument.underlying_name == "NIFTY", Instrument.option_type == "CE")
        .order_by(Instrument.expiry_date.desc())
        .limit(1)
    )
    assert inst is not None

    try:
        apply_runtime_overrides(
            trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
            live_execution_enabled=True,
            broker_adapter="angel_one",
            angel_static_ip="203.0.113.10",
            strategy_enforce_promotion_gate=False,
            ladder_enforce_live_gate=False,
        )
        prop = await svc.create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=inst.trading_symbol,
            side="BUY",
            analysis_snapshot={"expected_value_inr": "5000.00"},
        )
        approval = await svc.approve_proposal(db_session, user_id=user.id, proposal_id=prop.id)
        prop_id = prop.id
        approval_id = approval.id
        executor = LiveOrderExecutor(broker)

        with pytest.raises(asyncio.CancelledError):
            await executor.execute_approved_proposal(
                db_session,
                user_id=user.id,
                proposal_id=prop_id,
                approval_id=approval_id,
            )

        assert broker.place_order_calls == 1
        orphan = await db_session.scalar(select(BrokerOrder).where(BrokerOrder.proposal_id == prop_id))
        assert orphan is not None
        orphan_id = orphan.id
        assert orphan.status == "PENDING_SUBMIT"
        assert orphan.broker_order_id is None
        assert orphan.order_tag

        # Replay after crash must block (EXECUTING claim persists), and startup reconciler recovers by order_tag
        with pytest.raises(ConflictError):
            await executor.execute_approved_proposal(
                db_session,
                user_id=user.id,
                proposal_id=prop_id,
                approval_id=approval_id,
            )

        startup_res = await reconcile_startup_state(db_session, broker=broker)
        assert startup_res["orders_reconciled"] >= 1
        # Entry (1) + automatic broker SL placement (1) = 2 calls total (no duplicate entry!)
        assert broker.place_order_calls == 2

        db_session.expire_all()
        recovered_order = await db_session.get(BrokerOrder, orphan_id)
        recovered_prop = await db_session.get(TradeProposal, prop_id)
        pos = await db_session.scalar(select(Position).where(Position.proposal_id == prop_id))
        assert recovered_order is not None and recovered_order.status == "COMPLETE"
        assert recovered_order.broker_order_id is not None
        assert recovered_prop is not None and recovered_prop.status == "EXECUTED"
        assert pos is not None and pos.status == "OPEN"
        assert pos.sl_broker_order_id is not None  # H9 resting SL also placed!
    finally:
        clear_runtime_overrides()


async def test_c4_kill_switch_commits_flag_before_broker_cancel_failure(db_session) -> None:
    """C4: Kill switch persists kill_switch_active=True before cancelling orders even when cancel_order raises."""

    class _CancelFailingBroker(MockBrokerAdapter):
        async def cancel_order(self, broker_order_id: str, variety: str = "NORMAL") -> BrokerOrderResult:
            raise BrokerError(f"Simulated broker timeout cancelling {broker_order_id}")

    user = await _create_live_ready_user(db_session, username="c4_user", email="c4@aioptions.in")
    broker = _CancelFailingBroker()
    open_order = BrokerOrder(
        user_id=user.id,
        idempotency_key=f"open-ord-{uuid.uuid4().hex}",
        broker_name="angel_one",
        broker_order_id="BROKER-OPEN-1",
        order_tag="OPEN_TAG_1",
        exchange="NFO",
        trading_symbol="NIFTY26DEC24500CE",
        symbol_token="50001",
        side="BUY",
        order_type="LIMIT",
        product_type="INTRADAY",
        quantity=75,
        status="OPEN",
    )
    db_session.add(open_order)
    await db_session.commit()
    open_order_id = open_order.id
    uid = user.id

    ks_res = await activate_kill_switch(
        db_session,
        user_id=uid,
        reason="Emergency chaos test",
        trigger_source="TEST_CHAOS",
        broker=broker,
    )
    assert ks_res["kill_switch_active"] is True
    assert str(open_order_id) in ks_res["uncertain_order_ids"]

    db_session.expire_all()
    prof = await db_session.scalar(select(RiskProfile).where(RiskProfile.user_id == uid))
    ord_after = await db_session.get(BrokerOrder, open_order_id)
    evt = await db_session.scalar(
        select(BrokerOrderEvent).where(
            BrokerOrderEvent.broker_order_id_fk == open_order_id,
            BrokerOrderEvent.event_type == "KILL_SWITCH_CANCEL_ERROR",
        )
    )
    assert prof is not None and prof.kill_switch_active is True
    assert ord_after is not None and ord_after.status == "UNCERTAIN_RECONCILE"
    assert evt is not None


async def test_c6_duplicate_monitor_lock_contention_and_single_ws_session(db_session) -> None:
    """C6: Per-position lock blocks concurrent duplicate live exits; WS lease enforces single session."""
    clear_local_locks()
    broker = _ConfirmedMockBroker()
    user = await _create_live_ready_user(db_session, username="c6_user", email="c6@aioptions.in")
    pos = Position(
        user_id=user.id,
        strategy_code="TEST_LOCK",
        exchange="NFO",
        product_type="INTRADAY",
        holding_mode="INTRADAY",
        trading_symbol="NIFTY26DEC24500CE",
        symbol_token="50001",
        side="BUY",
        quantity=75,
        average_entry_price=Decimal("100.00"),
        current_price=Decimal("60.00"),
        initial_stop_loss_price=Decimal("80.00"),
        stop_loss_price=Decimal("80.00"),
        target_price=Decimal("150.00"),
        highest_favorable_price=Decimal("100.00"),
        status="OPEN",
    )
    db_session.add(pos)
    await db_session.commit()

    # Hold position lock while monitor runs -> monitor skips safely with ConflictError caught and 0 orders submitted
    async with acquire_position_lock(user.id, pos.id, ttl_seconds=30) as acquired:
        assert acquired is True
        mon = LivePositionMonitor(broker)
        mon_res = await mon.monitor_user_positions(db_session, user_id=user.id)
        assert mon_res["exited"] == []
        assert broker.place_order_calls == 0

    # Enforce single SmartWebSocketV2 session lock per client ID
    try:
        apply_runtime_overrides(
            angel_api_key="key",
            angel_client_id="CLIENT123",
            angel_password="pw",
            angel_totp_secret="JBSWY3DPEHPK3PXP",
        )
        got_worker_lock = await try_acquire_lease("ws:session_lock:CLIENT123", "worker-owner", ttl_seconds=60)
        assert got_worker_lock is True
        # Attempting another lease for the same account must be rejected
        second_attempt = await try_acquire_lease("ws:session_lock:CLIENT123", "inproc-owner", ttl_seconds=60)
        assert second_attempt is False
        assert live_streamer.is_connected is False
    finally:
        clear_runtime_overrides()
        clear_local_locks()


async def test_c7_mfa_step_up_on_all_sensitive_endpoints_and_setup_guard(client: AsyncClient, db_session) -> None:
    """C7: Enforce fresh MFA (<=5m) across live enable, approve, orders, risk raise, kill-switch & vault."""
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "c7@aioptions.in",
            "username": "c7_trader",
            "full_name": "C7 Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "c7_trader", "password": "StrongPassword#2026"},
    )
    no_mfa_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # 1. Without MFA enabled, ALL sensitive operations return 403
    assert (
        await client.post("/api/v1/risk/kill-switch/deactivate", headers=no_mfa_headers, json={"reason": "test"})
    ).status_code == 403
    assert (
        await client.put(
            "/api/v1/compliance/broker-credentials",
            headers=no_mfa_headers,
            json={
                "api_key": "abc",
                "client_id": "CL1",
                "password_or_pin": "1234",
                "totp_secret": "JBSWY3DPEHPK3PXP",
            },
        )
    ).status_code == 403
    assert (await client.delete("/api/v1/compliance/broker-credentials", headers=no_mfa_headers)).status_code == 403
    assert (
        await client.post(
            "/api/v1/system/mode",
            headers=no_mfa_headers,
            json={
                "trading_mode": "LIVE_APPROVAL_REQUIRED",
                "broker_adapter": "angel_one",
                "live_execution_enabled": True,
                "confirmed": True,
                "reason": "test",
            },
        )
    ).status_code == 403

    # Enroll MFA
    setup = await client.post("/api/v1/auth/mfa/setup", headers=no_mfa_headers, json={})
    assert setup.status_code == 200
    secret = setup.json()["secret"]
    ver = await client.post("/api/v1/auth/mfa/verify", headers=no_mfa_headers, json={"code": pyotp.TOTP(secret).now()})
    assert ver.status_code == 200
    mfa_headers = {"Authorization": f"Bearer {ver.json()['access_token']}"}

    # Re-setup MFA while already enabled MUST require current TOTP
    assert (await client.post("/api/v1/auth/mfa/setup", headers=mfa_headers, json={})).status_code in {401, 403}
    setup_rot = await client.post(
        "/api/v1/auth/mfa/setup",
        headers=mfa_headers,
        json={"current_code": pyotp.TOTP(secret).now()},
    )
    assert setup_rot.status_code == 200
    rotated_secret = setup_rot.json()["secret"]
    ver2 = await client.post(
        "/api/v1/auth/mfa/verify",
        headers=mfa_headers,
        json={"code": pyotp.TOTP(rotated_secret).now()},
    )
    mfa_headers = {"Authorization": f"Bearer {ver2.json()['access_token']}"}

    # Mint stale token (mfa_at = 10 min ago) & push DB session mfa_verified_at back 10 min
    user = await db_session.scalar(select(User).where(User.username == "c7_trader"))
    assert user is not None
    sess = await db_session.scalar(select(UserSession).where(UserSession.user_id == user.id))
    assert sess is not None
    stale_ts = utc_now() - timedelta(minutes=10)
    sess.mfa_verified_at = stale_ts
    await db_session.commit()

    stale_token, _ = JWTManager(get_settings()).create_access_token(
        user_id=str(user.id),
        role=user.role,
        session_id=str(sess.id),
        mfa_verified=True,
        mfa_verified_at=stale_ts,
    )
    stale_headers = {"Authorization": f"Bearer {stale_token}"}

    assert (
        await client.post("/api/v1/risk/kill-switch/activate", headers=stale_headers, json={"reason": "test"})
    ).status_code == 200
    # Stale MFA (>5m) blocks kill-switch deactivate and risk-limit raise
    assert (
        await client.post("/api/v1/risk/kill-switch/deactivate", headers=stale_headers, json={"reason": "test"})
    ).status_code == 403
    limits = (await client.get("/api/v1/risk/limits", headers=stale_headers)).json()
    assert (
        await client.put(
            "/api/v1/risk/limits",
            headers=stale_headers,
            json={**limits, "capital_inr": "500000.00", "confirmed": True},
        )
    ).status_code == 403

    # Step-up via POST /auth/mfa/step-up clears kill switch, then verify stale MFA blocks approve/orders too
    step_up = await client.post(
        "/api/v1/auth/mfa/step-up",
        headers=stale_headers,
        json={"code": pyotp.TOTP(rotated_secret).now()},
    )
    assert step_up.status_code == 200
    fresh_headers = {"Authorization": f"Bearer {step_up.json()['access_token']}"}
    assert (
        await client.post("/api/v1/risk/kill-switch/deactivate", headers=fresh_headers, json={"reason": "cleared"})
    ).status_code == 200

    # M-08 premium-floor sizing: fund the paper account + risk budget so
    # one lot fits (fixture setup, not an API capital raise).
    _c7_profile = await get_or_create_risk_profile(db_session, user.id)
    _c7_profile.capital_inr = Decimal("1000000.00")
    _c7_profile.risk_per_trade_pct = Decimal("1.00")
    _c7_profile.max_risk_per_trade_pct = Decimal("1.00")
    _c7_paper = await db_session.scalar(select(PaperAccount).where(PaperAccount.user_id == user.id))
    if _c7_paper is None:
        _c7_paper = PaperAccount(user_id=user.id)
        db_session.add(_c7_paper)
    _c7_paper.initial_capital_inr = Decimal("1000000.00")
    _c7_paper.cash_balance_inr = Decimal("1000000.00")
    await db_session.commit()

    chain = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=stale_headers)
    atm = next(s for s in chain.json()["strikes"] if s["is_atm"])["CE"]
    ltp = float(atm["ltp"])
    prop_res = await client.post(
        "/api/v1/approvals/proposals",
        headers=fresh_headers,
        json={
            "trading_symbol": atm["trading_symbol"],
            "side": "BUY",
            "stop_loss_price": f"{max(0.05, ltp - 2.5):.2f}",
            "target_price": f"{ltp + 5.0:.2f}",
        },
    )
    assert prop_res.status_code == 200, prop_res.text
    p_id = prop_res.json()["id"]
    assert (await client.post(f"/api/v1/approvals/{p_id}/approve", headers=stale_headers)).status_code == 403
    assert (
        await client.post(
            "/api/v1/trading/orders",
            headers=stale_headers,
            json={"proposal_id": p_id, "approval_id": str(uuid.uuid4())},
        )
    ).status_code == 403

    app_ok = await client.post(f"/api/v1/approvals/{p_id}/approve", headers=fresh_headers)
    assert app_ok.status_code == 200


async def test_c8_ws_rejects_public_positions_updates_and_isolates_users(client: AsyncClient, db_session) -> None:
    """C8: positions:updates is rejected and users can only subscribe to their own user:{uid}:positions channel."""
    headers1, _ = await _bootstrap_mfa_user(client, username="ws_u1", email="ws_u1@aioptions.in")
    u1 = await db_session.scalar(select(User).where(User.username == "ws_u1"))
    u2_id = uuid.uuid4()
    assert u1 is not None
    token1 = headers1["Authorization"].split(" ", 1)[1]

    app = create_app()
    _test_factory = async_sessionmaker(bind=db_session.bind, expire_on_commit=False)

    async def _override_db():
        async with _test_factory() as _s:
            yield _s

    app.dependency_overrides[get_db_session] = _override_db
    with TestClient(app) as tc:
        with tc.websocket_connect(f"/ws/v1/stream?token={token1}") as ws:
            hello = ws.receive_json()
            assert hello["event_type"] == "CONNECTED"

            # Global positions:updates must be denied
            ws.send_json({"action": "subscribe", "channels": ["positions:updates"]})
            sub1 = ws.receive_json()
            assert sub1["event_type"] == "SUBSCRIBED"
            assert "positions:updates" in sub1["rejected"]
            assert "positions:updates" not in sub1["accepted"]

            # Cross-tenant user:{other_id}:positions must be denied
            other_ch = f"user:{u2_id}:positions"
            ws.send_json({"action": "subscribe", "channels": [other_ch]})
            sub2 = ws.receive_json()
            assert sub2["event_type"] == "SUBSCRIBED"
            assert other_ch in sub2["rejected"]
            assert other_ch not in sub2["accepted"]

            # Own user:{uid}:positions succeeds
            own_ch = f"user:{u1.id}:positions"
            ws.send_json({"action": "subscribe", "channels": [own_ch]})
            sub_ok = ws.receive_json()
            assert sub_ok["event_type"] == "SUBSCRIBED"
            assert own_ch in sub_ok["accepted"]


async def test_c9_c12_equity_sizing_ratio_spread_stress_loss_and_qty_assert(client: AsyncClient, db_session) -> None:
    """C9-C12: Reject max_loss override, size by broker_equity, enforce stress loss & 1:2 ratios, assert qty."""
    headers, _ = await _bootstrap_mfa_user(client, username="c10_user", email="c10@aioptions.in")
    # Passing deleted client max_loss_per_lot_inr field to /approvals/proposals is rejected (422)
    bad_prop = await client.post(
        "/api/v1/approvals/proposals",
        headers=headers,
        json={
            "trading_symbol": "NIFTY24DEC24500CE",
            "side": "BUY",
            "max_loss_per_lot_inr": "100.00",
        },
    )
    assert bad_prop.status_code == 422

    broker = _ConfirmedMockBroker(initial_cash_inr=Decimal("50000.00"))
    # Set huge stale profile.capital_inr (5,000,000) vs 50,000 broker equity -> sizing uses broker_equity!
    user = await db_session.scalar(select(User).where(User.username == "c10_user"))
    assert user is not None
    profile = await get_or_create_risk_profile(db_session, user.id)
    profile.capital_inr = Decimal("5000000.00")
    profile.risk_per_trade_pct = Decimal("2.00")  # 2% of 50k = 1000 budget (vs 100k on stale profile!)
    profile.max_risk_per_trade_pct = Decimal("5.00")
    profile.allow_naked_short = True
    _existing_cred = await db_session.scalar(
        select(EncryptedBrokerCredential).where(
            EncryptedBrokerCredential.user_id == user.id,
            EncryptedBrokerCredential.broker_name == "angel_one",
        )
    )
    if _existing_cred is None:
        db_session.add(
            EncryptedBrokerCredential(
                user_id=user.id,
                broker_name="angel_one",
                encrypted_payload=CryptoVault(get_settings().encryption_master_key).encrypt_dict(
                    {"api_key": "k", "client_id": "A1", "password": "p", "totp_secret": "JBSWY3DPEHPK3PXP"},
                    aad=f"{user.id}:angel_one",
                ),
                static_ip_registered="203.0.113.10",
                is_active=True,
            )
        )
        await db_session.flush()
    for code, _ in REQUIRED_COMPLIANCE_CHECKS:
        await attest_compliance_check(
            db_session, user_id=user.id, check_code=code, is_satisfied=True, evidence_note="ok"
        )
    await db_session.commit()

    # C12: RiskEngine rejects undefined-risk without stress_loss_per_lot_inr (no margin substitution!)
    engine = DeterministicRiskEngine()
    now = utc_now()
    no_stress_out = engine.evaluate(
        profile,
        RiskEvaluationInput(
            user_id=user.id,
            execution_mode="LIVE_APPROVAL_REQUIRED",
            underlying_name="NIFTY",
            trading_symbol="NIFTYTESTCE",
            instrument_active=True,
            is_eligible_fno=True,
            expiry_date=(now + timedelta(days=2)).date(),
            lot_size=75,
            freeze_quantity=1800,
            side="SELL",
            is_defined_risk=False,
            is_multi_leg=False,
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("130.00"),
            target_price=Decimal("50.00"),
            bid_price=Decimal("99.50"),
            ask_price=Decimal("100.50"),
            live_ltp=Decimal("100.00"),
            quote_ts_utc=now,
            quote_provenance="LIVE",
            available_funds_inr=Decimal("500000.00"),
            broker_equity_inr=Decimal("500000.00"),
            required_margin_per_lot_inr=Decimal("150000.00"),
            margin_is_estimated=False,
            stress_loss_per_lot_inr=None,
            compliance_gate_passed=True,
        ),
    )
    assert no_stress_out.passed is False
    assert "R06_MAX_LOSS_CALCULATED" in no_stress_out.failed_rules

    # C10 + ratio spread preservation (1:2 BUY/SELL) + C10 quantity mismatch tamper abort
    svc = ProposalApprovalService(broker)
    await svc.market_svc.sync_instruments(db_session)
    ces = (
        await db_session.scalars(
            select(Instrument)
            .where(
                Instrument.underlying_name == "NIFTY",
                Instrument.option_type == "CE",
                Instrument.strike_price >= Decimal("24500"),
            )
            .order_by(Instrument.expiry_date.asc(), Instrument.strike_price.asc())
            .limit(6)
        )
    ).all()
    ces = [c for c in ces if c.expiry_date == ces[0].expiry_date]
    assert len(ces) >= 2
    ce1, ce2 = ces[0], ces[1]

    broker._cash_inr = Decimal("50000000.00")
    profile.capital_inr = Decimal("500000.00")
    profile.risk_per_trade_pct = Decimal("1.00")
    profile.max_risk_per_trade_pct = Decimal("1.50")
    profile.intraday_risk_pct = Decimal("1.00")
    profile.daily_loss_limit_pct = Decimal("50.00")
    profile.weekly_loss_limit_pct = Decimal("50.00")
    profile.max_open_exposure_pct = Decimal("90.00")
    await db_session.commit()

    # Check broker equity (450k) vs stale profile.capital_inr (5M) governs single-leg sizing in LIVE mode
    try:
        apply_runtime_overrides(
            trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
            live_execution_enabled=True,
            broker_adapter="angel_one",
            angel_static_ip="203.0.113.10",
            strategy_enforce_promotion_gate=False,
            ladder_enforce_live_gate=False,
        )
        small_broker = _ConfirmedMockBroker(initial_cash_inr=Decimal("2000000.00"))
        profile.capital_inr = Decimal("5000000.00")
        await db_session.commit()
        small_svc = ProposalApprovalService(small_broker)
        single_prop = await small_svc.create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=ce1.trading_symbol,
            side="BUY",
            analysis_snapshot={"expected_value_inr": "5000.00"},
        )
        # Max loss must stay within 1.5% directional sleeve of 2M broker equity (30k), NOT of stale 5M profile (75k)!
        assert single_prop.max_loss_inr <= Decimal("30000.00")

        ratio_prop = await svc.create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=ce1.trading_symbol,
            strategy_code="BULL_CALL_SPREAD",
            legs_override=[
                {"trading_symbol": ce1.trading_symbol, "side": "BUY", "ratio": 1},
                {"trading_symbol": ce2.trading_symbol, "side": "SELL", "ratio": 2},
            ],
            analysis_snapshot={"expected_value_inr": "100000.00"},
        )
        assert ratio_prop.legs_payload is not None and len(ratio_prop.legs_payload) == 2
        ratios = {leg["side"]: leg["quantity"] for leg in ratio_prop.legs_payload}
        assert ratios["SELL"] == ratios["BUY"] * 2  # 1:2 ratio preserved!

        # Tampering quantity triggers re-computed mismatch assert before order submission
        approval = await svc.approve_proposal(db_session, user_id=user.id, proposal_id=ratio_prop.id)
        ratio_prop.quantity = ratio_prop.quantity + ce1.lot_size
        # Also re-sign binding hash & approval snapshot so test reaches C10 risk quantity assertion directly
        new_hash = compute_proposal_binding_hash(
            proposal_id=ratio_prop.id,
            underlying_name=ratio_prop.underlying_name,
            trading_symbol=ratio_prop.trading_symbol,
            expiry_date=ratio_prop.expiry_date,
            strike_price=ratio_prop.strike_price,
            option_type=ratio_prop.option_type,
            side=ratio_prop.side,
            quantity=ratio_prop.quantity,
            order_type=ratio_prop.order_type,
            proposed_entry_price=ratio_prop.proposed_entry_price,
            stop_loss_price=ratio_prop.stop_loss_price,
            target_price=ratio_prop.target_price,
            max_loss_inr=ratio_prop.max_loss_inr,
            strategy_version_id=ratio_prop.strategy_version_id,
            legs_payload=ratio_prop.legs_payload,
            product_type=ratio_prop.product_type,
            holding_mode=ratio_prop.holding_mode,
            trailing_sl_pct=ratio_prop.trailing_sl_pct,
            snapshot_subset=execution_snapshot_subset(ratio_prop.analysis_snapshot),
        )
        ratio_prop.binding_hash = new_hash
        approval.bound_hash = new_hash
        await db_session.commit()

        executor = LiveOrderExecutor(broker)
        with pytest.raises(SafetyViolationError, match="Recomputed quantity .* != approved quantity") as exc_info:
            await executor.execute_approved_proposal(
                db_session,
                user_id=user.id,
                proposal_id=ratio_prop.id,
                approval_id=approval.id,
            )
        assert exc_info.value.code == "QUANTITY_MISMATCH_INVALIDATED"
    finally:
        clear_runtime_overrides()


async def test_h8_h11_basket_partial_flatten_and_position_drift_reconciliation(db_session) -> None:
    """H8: Basket flattens filled wing on SELL reject; H11: detects untracked & mismatched positions."""

    class _RejectSellLegBroker(_ConfirmedMockBroker):
        async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
            # First time BUY leg fills; first SELL entry rejects; flatten SELL ("FLT") accepted
            if order.side.upper() == "SELL" and order.order_tag and "FLT" not in order.order_tag:
                return BrokerOrderResult(
                    accepted=False,
                    uncertain=False,
                    broker_order_id=None,
                    status="REJECTED",
                    message="RMS margin shortfall on short leg",
                )
            return await super().place_order(order)

    broker = _RejectSellLegBroker(initial_cash_inr=Decimal("2000000.00"))
    user = await _create_live_ready_user(db_session, username="h8_user", email="h8@aioptions.in")
    svc = ProposalApprovalService(broker)
    await svc.market_svc.sync_instruments(db_session)
    ces = (
        await db_session.scalars(
            select(Instrument)
            .where(
                Instrument.underlying_name == "NIFTY",
                Instrument.option_type == "CE",
                Instrument.strike_price >= Decimal("24500"),
            )
            .order_by(Instrument.expiry_date.asc(), Instrument.strike_price.asc())
            .limit(6)
        )
    ).all()
    ces = [c for c in ces if c.expiry_date == ces[0].expiry_date][:2]
    assert len(ces) == 2

    try:
        apply_runtime_overrides(
            trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
            live_execution_enabled=True,
            broker_adapter="angel_one",
            angel_static_ip="203.0.113.10",
            strategy_enforce_promotion_gate=False,
            ladder_enforce_live_gate=False,
        )
        prop = await svc.create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=ces[0].trading_symbol,
            strategy_code="BULL_CALL_SPREAD",
            legs_override=[
                {"trading_symbol": ces[0].trading_symbol, "side": "BUY", "ratio": 1},
                {"trading_symbol": ces[1].trading_symbol, "side": "SELL", "ratio": 1},
            ],
            analysis_snapshot={"expected_value_inr": "5000.00"},
        )
        approval = await svc.approve_proposal(db_session, user_id=user.id, proposal_id=prop.id)
        prop_id = prop.id
        uid = user.id
        executor = LiveOrderExecutor(broker, hedge_poll_attempts=2, hedge_poll_interval_s=0.01)

        exec_res = await executor.execute_approved_proposal(
            db_session,
            user_id=uid,
            proposal_id=prop_id,
            approval_id=approval.id,
        )
        assert exec_res["aborted"] is True
        assert exec_res["status"] == "PARTIAL_ABORTED"
        assert any(a["action"] == "FLATTEN" for a in exec_res["cleanup_actions"])

        db_session.expire_all()
        aborted_prop = await db_session.get(TradeProposal, prop_id)
        flatten_orders = (
            await db_session.scalars(
                select(BrokerOrder).where(
                    BrokerOrder.proposal_id == prop_id,
                    BrokerOrder.order_purpose == "FLATTEN",
                )
            )
        ).all()
        assert aborted_prop is not None and aborted_prop.status == "PARTIAL_ABORTED"
        assert len(flatten_orders) == 1
        assert flatten_orders[0].side == "SELL"

        # H11: Position-level reconciliation adopts untracked broker positions and fixes qty drift
        drift_broker = MockBrokerAdapter()
        drift_broker._positions["NFO:50099:INTRADAY"] = BrokerPositionItem(
            exchange="NFO",
            trading_symbol="NIFTY24DEC24600CE",
            symbol_token="50099",
            product_type="INTRADAY",
            net_quantity=150,
            buy_avg_price=Decimal("85.00"),
            sell_avg_price=Decimal("0.00"),
            ltp=Decimal("92.00"),
            realized_pnl_inr=Decimal("0.00"),
            unrealized_pnl_inr=Decimal("1050.00"),
        )
        # Seed a mismatched DB position as well
        db_session.add(
            Position(
                user_id=uid,
                strategy_code="MANUAL_SEED",
                exchange="NFO",
                product_type="INTRADAY",
                holding_mode="INTRADAY",
                trading_symbol="NIFTY24DEC24700PE",
                symbol_token="50100",
                side="BUY",
                quantity=75,
                average_entry_price=Decimal("50.00"),
                current_price=Decimal("52.00"),
                initial_stop_loss_price=Decimal("35.00"),
                stop_loss_price=Decimal("35.00"),
                target_price=Decimal("80.00"),
                highest_favorable_price=Decimal("52.00"),
                status="OPEN",
            )
        )
        drift_broker._positions["NFO:50100:INTRADAY"] = BrokerPositionItem(
            exchange="NFO",
            trading_symbol="NIFTY24DEC24700PE",
            symbol_token="50100",
            product_type="INTRADAY",
            net_quantity=150,
            buy_avg_price=Decimal("50.00"),
            sell_avg_price=Decimal("0.00"),
            ltp=Decimal("54.00"),
            realized_pnl_inr=Decimal("0.00"),
            unrealized_pnl_inr=Decimal("600.00"),
        )
        await db_session.commit()

        drift_res = await reconcile_broker_positions(db_session, broker=drift_broker, user_id=uid)
        assert drift_res["adopted"] == 1
        assert drift_res["qty_mismatches"] == 1

        adopted_row = await db_session.scalar(
            select(Position).where(Position.user_id == uid, Position.trading_symbol == "NIFTY24DEC24600CE")
        )
        fixed_row = await db_session.scalar(
            select(Position).where(Position.user_id == uid, Position.trading_symbol == "NIFTY24DEC24700PE")
        )
        crit_events = (
            await db_session.scalars(
                select(RiskEvent).where(RiskEvent.user_id == uid, RiskEvent.severity == "CRITICAL")
            )
        ).all()
        assert adopted_row is not None and adopted_row.quantity == 150
        assert fixed_row is not None and fixed_row.quantity == 150
        assert len(crit_events) >= 2
    finally:
        clear_runtime_overrides()


async def test_h8_basket_unfilled_buy_hedge_cancels_and_blocks_sell_leg(db_session) -> None:
    """H8: When resting BUY hedge fails to fill within poll window, it is cancelled and SELL leg is never placed."""
    from app.brokers.base import BrokerOrderStatusItem

    class _RestingBuyTimeoutBroker(_ConfirmedMockBroker):
        def __init__(self) -> None:
            super().__init__(initial_cash_inr=Decimal("2000000.00"))
            self.sell_submitted = False
            self.cancelled_ids: list[str] = []

        async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
            self.place_order_calls += 1
            if order.side.upper() == "SELL":
                self.sell_submitted = True
                return await super().place_order(order)
            oid = f"RESTING-{uuid.uuid4().hex[:8].upper()}"
            self._orders[oid] = BrokerOrderStatusItem(
                broker_order_id=oid,
                trading_symbol=order.trading_symbol,
                symbol_token=order.symbol_token,
                side=order.side,
                order_type=order.order_type,
                quantity=order.quantity,
                filled_quantity=0,
                average_price=Decimal("0.00"),
                status="OPEN",
                order_tag=order.order_tag,
                updated_at_utc=utc_now(),
            )
            return BrokerOrderResult(
                accepted=True,
                uncertain=False,
                broker_order_id=oid,
                status="OPEN",
                message="Resting buy order",
            )

        async def cancel_order(self, broker_order_id: str, variety: str = "NORMAL") -> BrokerOrderResult:
            self.cancelled_ids.append(broker_order_id)
            return await super().cancel_order(broker_order_id, variety=variety)

    broker = _RestingBuyTimeoutBroker()
    user = await _create_live_ready_user(db_session, username="h8_wait", email="h8_wait@aioptions.in")
    svc = ProposalApprovalService(broker)
    await svc.market_svc.sync_instruments(db_session)
    ces = (
        await db_session.scalars(
            select(Instrument)
            .where(
                Instrument.underlying_name == "NIFTY",
                Instrument.option_type == "CE",
                Instrument.strike_price >= Decimal("24500"),
            )
            .order_by(Instrument.expiry_date.asc(), Instrument.strike_price.asc())
            .limit(6)
        )
    ).all()
    ces = [c for c in ces if c.expiry_date == ces[0].expiry_date][:2]
    assert len(ces) == 2

    try:
        apply_runtime_overrides(
            trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
            live_execution_enabled=True,
            broker_adapter="angel_one",
            angel_static_ip="203.0.113.10",
            strategy_enforce_promotion_gate=False,
            ladder_enforce_live_gate=False,
        )
        prop = await svc.create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=ces[0].trading_symbol,
            strategy_code="BULL_CALL_SPREAD",
            legs_override=[
                {"trading_symbol": ces[0].trading_symbol, "side": "BUY", "ratio": 1},
                {"trading_symbol": ces[1].trading_symbol, "side": "SELL", "ratio": 1},
            ],
            analysis_snapshot={"expected_value_inr": "5000.00"},
        )
        approval = await svc.approve_proposal(db_session, user_id=user.id, proposal_id=prop.id)
        prop_id = prop.id
        uid = user.id
        executor = LiveOrderExecutor(broker, hedge_poll_attempts=2, hedge_poll_interval_s=0.01)

        exec_res = await executor.execute_approved_proposal(
            db_session,
            user_id=uid,
            proposal_id=prop_id,
            approval_id=approval.id,
        )
        assert exec_res["aborted"] is True
        assert exec_res["status"] == "PARTIAL_ABORTED"
        assert broker.sell_submitted is False
        assert len(broker.cancelled_ids) == 1
        db_session.expire_all()
        aborted = await db_session.get(TradeProposal, prop_id)
        assert aborted is not None and aborted.status == "PARTIAL_ABORTED"
    finally:
        clear_runtime_overrides()
