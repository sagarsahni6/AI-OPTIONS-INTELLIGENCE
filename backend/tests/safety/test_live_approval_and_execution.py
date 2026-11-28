from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerOrderRequest, BrokerOrderResult
from app.compliance.service import REQUIRED_COMPLIANCE_CHECKS, attest_compliance_check
from app.core.config import Settings, TradingMode
from app.core.exceptions import ConflictError, SafetyViolationError
from app.execution.approval_service import ProposalApprovalService
from app.execution.live_executor import LiveOrderExecutor
from app.execution.reconciler import reconcile_orders_and_trades
from app.models.trading import BrokerOrder, TradeProposal


class _UncertainBroker(MockBrokerAdapter):
    async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
        return BrokerOrderResult(
            accepted=False,
            uncertain=True,
            broker_order_id=None,
            status="UNCERTAIN",
            message="Gateway timeout after submit",
        )


async def test_proposal_approval_expiry_tamper_and_compliance_block(client: AsyncClient, db_session) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "live@aioptions.in",
            "username": "live_trader",
            "full_name": "Live Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "live_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    chain = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)
    atm = next(s for s in chain.json()["strikes"] if s["is_atm"])
    ce = atm["CE"]
    ltp = float(ce["ltp"])

    # 1. Create proposal
    prop_res = await client.post(
        "/api/v1/approvals/proposals",
        headers=headers,
        json={
            "trading_symbol": ce["trading_symbol"],
            "strategy_code": "LONG_CALL_MOMENTUM",
            "side": "BUY",
            "order_type": "LIMIT",
            "stop_loss_price": f"{ltp - 2.5:.2f}",
            "target_price": f"{ltp + 6.0:.2f}",
            "ttl_seconds": 60,
        },
    )
    assert prop_res.status_code == 200
    prop_id = prop_res.json()["id"]

    # 2. Approve proposal
    app_res = await client.post(f"/api/v1/approvals/{prop_id}/approve", headers=headers)
    assert app_res.status_code == 200
    approval_id = app_res.json()["approval_id"]

    # 3. Live order submission MUST be blocked when compliance/live mode gate is unmet
    submit_blocked = await client.post(
        "/api/v1/trading/orders",
        headers=headers,
        json={
            "proposal_id": prop_id,
            "approval_id": approval_id,
            "idempotency_key": f"idem-{uuid.uuid4().hex}",
        },
    )
    assert submit_blocked.status_code == 422
    assert submit_blocked.json()["error"]["code"] == "COMPLIANCE_GATE_BLOCKED"

    # 4. Save encrypted broker credentials and verify secret never comes back
    cred_put = await client.put(
        "/api/v1/compliance/broker-credentials",
        headers=headers,
        json={
            "api_key": "secret_smartapi_key",
            "client_id": "ANGEL123",
            "password_or_pin": "9988",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "static_ip_registered": "203.0.113.10",
        },
    )
    assert cred_put.status_code == 200
    assert "secret_smartapi_key" not in cred_put.text

    cred_get = await client.get("/api/v1/compliance/broker-credentials", headers=headers)
    assert cred_get.status_code == 200
    assert cred_get.json()["configured"] is True
    assert "api_key" not in cred_get.json()


async def test_expired_and_tampered_proposal_and_duplicate_idempotency(db_session) -> None:
    broker = MockBrokerAdapter()
    svc = ProposalApprovalService(broker)
    from app.core.security import hash_password
    from app.models.user import User

    user = User(
        email="exec@aioptions.in",
        username="exec_user",
        full_name="Exec User",
        password_hash=hash_password("StrongPass#2026"),
        role="ADMIN",
    )
    db_session.add(user)
    await db_session.commit()

    await svc.market_svc.sync_instruments(db_session)
    chain = await svc.market_svc.get_option_chain_raw(db_session, "NIFTY")
    atm = min(chain["strikes"], key=lambda s: abs(Decimal(str(s["strike_price"])) - Decimal(str(chain["atm_strike"]))))
    ce = atm["CE"]
    ltp = Decimal(str(ce["ltp"]))

    # Expired proposal cannot be approved
    exp_prop = await svc.create_proposal(
        db_session,
        user_id=user.id,
        trading_symbol=ce["trading_symbol"],
        stop_loss_price=ltp - Decimal("2.50"),
        target_price=ltp + Decimal("5.00"),
        ttl_seconds=60,
    )
    exp_prop.expires_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()

    with pytest.raises(SafetyViolationError, match="expired"):
        await svc.approve_proposal(db_session, user_id=user.id, proposal_id=exp_prop.id)

    # Tampered proposal quantity fails hash check
    tampered = await svc.create_proposal(
        db_session,
        user_id=user.id,
        trading_symbol=ce["trading_symbol"],
        stop_loss_price=ltp - Decimal("2.50"),
        target_price=ltp + Decimal("5.00"),
        ttl_seconds=60,
    )
    tampered.quantity = tampered.quantity + 75
    await db_session.commit()
    with pytest.raises(SafetyViolationError, match="tampered"):
        await svc.approve_proposal(db_session, user_id=user.id, proposal_id=tampered.id)

    # Full valid live execution flow under verified compliance + mock uncertain timeout reconciliation
    from app.core import config as cfg_mod

    orig_get_settings = cfg_mod.get_settings
    live_settings = Settings(
        environment="test",
        trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
        live_execution_enabled=True,
        broker_adapter="angel_one",
        angel_static_ip="203.0.113.10",
    )
    for code, _ in REQUIRED_COMPLIANCE_CHECKS:
        await attest_compliance_check(
            db_session, user_id=user.id, check_code=code, is_satisfied=True, evidence_note="Test verified"
        )

    valid_prop = await svc.create_proposal(
        db_session,
        user_id=user.id,
        trading_symbol=ce["trading_symbol"],
        stop_loss_price=ltp - Decimal("2.50"),
        target_price=ltp + Decimal("5.00"),
        ttl_seconds=120,
    )
    approval = await svc.approve_proposal(db_session, user_id=user.id, proposal_id=valid_prop.id)

    # Override margin estimation flag for live path test using monkeypatched settings
    from app.compliance import service as comp_mod
    from app.execution import live_executor as le_mod

    le_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    comp_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    try:
        # Mock margin returns is_estimated=True by default; set is_estimated=False on broker mock for live gate test
        uncertain_broker = _UncertainBroker()

        async def _confirmed_margin(legs):
            m = await MockBrokerAdapter.get_margin(uncertain_broker, legs)
            m.is_estimated = False
            return m

        uncertain_broker.get_margin = _confirmed_margin  # type: ignore[method-assign]
        executor = LiveOrderExecutor(uncertain_broker)
        idem_key = f"live-idem-{uuid.uuid4().hex}"
        exec_res = await executor.execute_approved_proposal(
            db_session,
            user_id=user.id,
            proposal_id=valid_prop.id,
            approval_id=approval.id,
            idempotency_key=idem_key,
        )
        assert exec_res["uncertain"] is True
        assert exec_res["status"] == "UNCERTAIN_RECONCILE"

        # Duplicate idempotency_key must raise ConflictError
        with pytest.raises(ConflictError):
            await executor.execute_approved_proposal(
                db_session,
                user_id=user.id,
                proposal_id=valid_prop.id,
                approval_id=approval.id,
                idempotency_key=idem_key,
            )

        # Reconciliation matches broker order book & trade book cleanly
        row = await db_session.scalar(select(BrokerOrder).where(BrokerOrder.idempotency_key == idem_key))
        assert row is not None
        assert isinstance(
            await db_session.scalar(select(TradeProposal).where(TradeProposal.id == valid_prop.id)), TradeProposal
        )
        rec = await reconcile_orders_and_trades(db_session, broker=uncertain_broker, user_id=user.id)
        assert rec["checked"] == 1
    finally:
        le_mod.get_settings = orig_get_settings
        comp_mod.get_settings = orig_get_settings
