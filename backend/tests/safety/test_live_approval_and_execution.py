from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pyotp
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerOrderRequest, BrokerOrderResult
from app.compliance.service import REQUIRED_COMPLIANCE_CHECKS, attest_compliance_check
from app.core.config import Settings, TradingMode, get_settings
from app.core.exceptions import ConflictError, SafetyViolationError
from app.core.security import CryptoVault
from app.execution.approval_service import ProposalApprovalService
from app.execution.live_executor import LiveOrderExecutor
from app.execution.reconciler import reconcile_orders_and_trades
from app.models.trading import BrokerOrder, TradeProposal
from app.models.user import EncryptedBrokerCredential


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
    raw_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    mfa_setup = await client.post("/api/v1/auth/mfa/setup", headers=raw_headers, json={})
    assert mfa_setup.status_code == 200
    secret = mfa_setup.json()["secret"]
    mfa_ver = await client.post(
        "/api/v1/auth/mfa/verify",
        headers=raw_headers,
        json={"code": pyotp.TOTP(secret).now()},
    )
    assert mfa_ver.status_code == 200
    mfa_login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "live_trader", "password": "StrongPassword#2026", "mfa_code": pyotp.TOTP(secret).now()},
    )
    assert mfa_login.status_code == 200
    headers = {"Authorization": f"Bearer {mfa_login.json()['access_token']}"}

    # M-08 premium-floor sizing needs a risk budget that can carry 1 lot
    from app.models.risk import RiskProfile
    from app.models.user import User

    _user = await db_session.scalar(select(User).where(User.username == "live_trader"))
    _profile = await db_session.scalar(select(RiskProfile).where(RiskProfile.user_id == _user.id))
    if _profile is None:
        _profile = RiskProfile(user_id=_user.id)
        db_session.add(_profile)
    _profile.capital_inr = Decimal("2000000.00")
    _profile.risk_per_trade_pct = Decimal("1.00")
    _profile.max_risk_per_trade_pct = Decimal("1.50")
    _profile.intraday_risk_pct = Decimal("1.00")
    from app.models.paper import PaperAccount

    _acc = await db_session.scalar(select(PaperAccount).where(PaperAccount.user_id == _user.id))
    if _acc is None:
        _acc = PaperAccount(
            user_id=_user.id, initial_capital_inr=Decimal("2000000.00"), cash_balance_inr=Decimal("2000000.00")
        )
        db_session.add(_acc)
    else:
        _acc.initial_capital_inr = Decimal("2000000.00")
        _acc.cash_balance_inr = Decimal("2000000.00")
    await db_session.commit()

    chain_meta = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)
    far_expiry = chain_meta.json()["available_expiries"][-1]
    chain = await client.get(
        f"/api/v1/market/options/chain?underlying=NIFTY&expiry_date={far_expiry}", headers=headers
    )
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
    # H-10: a PAPER-mode proposal can never execute live; the mode
    # mismatch blocks before the compliance gate is even reached.
    assert submit_blocked.json()["error"]["code"] == "EXECUTION_MODE_MISMATCH"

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
    broker = MockBrokerAdapter(initial_cash_inr=Decimal("2000000.00"))
    svc = ProposalApprovalService(broker)
    from app.core.security import CryptoVault, hash_password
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
    from app.models.risk import RiskProfile

    db_session.add(
        RiskProfile(
            user_id=user.id,
            capital_inr=Decimal("2000000.00"),
            risk_per_trade_pct=Decimal("1.00"),
            max_risk_per_trade_pct=Decimal("1.50"),
            intraday_risk_pct=Decimal("1.00"),
            daily_loss_limit_pct=Decimal("10.00"),
            weekly_loss_limit_pct=Decimal("20.00"),
        )
    )
    from app.models.paper import PaperAccount

    db_session.add(
        PaperAccount(
            user_id=user.id,
            initial_capital_inr=Decimal("2000000.00"),
            cash_balance_inr=Decimal("2000000.00"),
        )
    )
    await db_session.commit()

    await svc.market_svc.sync_instruments(db_session)
    chain_meta = await svc.market_svc.get_option_chain_raw(db_session, "NIFTY")
    chain = await svc.market_svc.get_option_chain_raw(
        db_session, "NIFTY", expiry_date=chain_meta["available_expiries"][-1]
    )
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
        strategy_enforce_promotion_gate=False,
        ladder_enforce_live_gate=False,
    )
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
            db_session, user_id=user.id, check_code=code, is_satisfied=True, evidence_note="Test verified"
        )

    # H-10: the executable proposal must be created in LIVE mode.
    from app.compliance import service as comp_mod
    from app.execution import approval_service as app_svc_mod
    from app.execution import live_executor as le_mod

    uncertain_broker = _UncertainBroker(initial_cash_inr=Decimal("2000000.00"))

    async def _confirmed_margin(legs):
        m = await MockBrokerAdapter.get_margin(uncertain_broker, legs)
        m.is_estimated = False
        return m

    uncertain_broker.get_margin = _confirmed_margin  # type: ignore[method-assign]
    from app.strategies import promotion as promo_mod
    from app.strategies import scaling_ladder as ladder_mod

    app_svc_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    promo_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    ladder_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    try:
        live_svc = ProposalApprovalService(uncertain_broker)
        valid_prop = await live_svc.create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=ce["trading_symbol"],
            stop_loss_price=ltp - Decimal("2.50"),
            target_price=ltp + Decimal("5.00"),
            ttl_seconds=120,
            analysis_snapshot={"expected_value_inr": "5000.00"},
        )
        approval = await live_svc.approve_proposal(db_session, user_id=user.id, proposal_id=valid_prop.id)
    finally:
        app_svc_mod.get_settings = orig_get_settings
        promo_mod.get_settings = orig_get_settings
        ladder_mod.get_settings = orig_get_settings
        promo_mod.get_settings = orig_get_settings
        ladder_mod.get_settings = orig_get_settings
        promo_mod.get_settings = orig_get_settings
        ladder_mod.get_settings = orig_get_settings

    le_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    promo_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    ladder_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    comp_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    try:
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

        # Server-derived idempotency key from approval ID ignores client keys
        row = await db_session.scalar(
            select(BrokerOrder).where(BrokerOrder.idempotency_key == f"approval-{approval.id}")
        )
        assert row is not None
        assert isinstance(
            await db_session.scalar(select(TradeProposal).where(TradeProposal.id == valid_prop.id)), TradeProposal
        )
        rec = await reconcile_orders_and_trades(db_session, broker=uncertain_broker, user_id=user.id)
        assert rec["checked"] == 1

        # Emergency live position exit actually submits a closing broker order and logs PositionEvent
        from app.api.v1.trading import exit_live_position
        from app.models.trading import Position, PositionEvent

        open_pos = Position(
            user_id=user.id,
            proposal_id=valid_prop.id,
            trading_symbol=ce["trading_symbol"],
            symbol_token=ce["token"] if "token" in ce else "50001",
            side="BUY",
            quantity=75,
            average_entry_price=ltp,
            current_price=ltp,
            stop_loss_price=ltp - Decimal("2.50"),
            target_price=ltp + Decimal("5.00"),
            status="OPEN",
        )
        db_session.add(open_pos)
        await db_session.commit()

        from app.brokers import factory as broker_factory_mod

        orig_get_broker = broker_factory_mod.get_broker_adapter
        import app.api.v1.trading as trading_api_mod

        trading_api_mod.get_broker_adapter = lambda: MockBrokerAdapter()  # type: ignore[assignment]
        try:
            exit_res = await exit_live_position(open_pos.id, user, db_session)
            assert exit_res["status"] == "EXIT_PENDING"
            assert exit_res["broker_accepted"] is True
            assert exit_res["broker_order_id"] is not None
            ev = await db_session.scalar(select(PositionEvent).where(PositionEvent.position_id == open_pos.id))
            assert ev is not None and ev.event_type == "EXIT_ORDER_SUBMITTED"
        finally:
            trading_api_mod.get_broker_adapter = orig_get_broker
    finally:
        le_mod.get_settings = orig_get_settings
        comp_mod.get_settings = orig_get_settings
        promo_mod.get_settings = orig_get_settings
        ladder_mod.get_settings = orig_get_settings


async def test_live_mode_proposal_uses_confirmed_margin_and_compliance_gate(db_session) -> None:
    from app.core import config as cfg_mod
    from app.core.security import hash_password
    from app.execution import approval_service as app_svc_mod
    from app.models.user import User
    from app.risk.kill_switch import activate_kill_switch, deactivate_kill_switch

    user = User(
        email="liveprop@aioptions.in",
        username="live_prop_user",
        full_name="Live Prop User",
        password_hash=hash_password("StrongPass#2026"),
        role="ADMIN",
    )
    db_session.add(user)
    await db_session.commit()
    from app.models.risk import RiskProfile

    db_session.add(
        RiskProfile(
            user_id=user.id,
            capital_inr=Decimal("2000000.00"),
            risk_per_trade_pct=Decimal("1.00"),
            max_risk_per_trade_pct=Decimal("1.50"),
            intraday_risk_pct=Decimal("1.00"),
            daily_loss_limit_pct=Decimal("10.00"),
            weekly_loss_limit_pct=Decimal("20.00"),
        )
    )
    from app.models.paper import PaperAccount

    db_session.add(
        PaperAccount(
            user_id=user.id,
            initial_capital_inr=Decimal("2000000.00"),
            cash_balance_inr=Decimal("2000000.00"),
        )
    )
    await db_session.commit()

    broker = MockBrokerAdapter(initial_cash_inr=Decimal("2000000.00"))

    async def _confirmed_margin(legs):
        m = await MockBrokerAdapter.get_margin(broker, legs)
        m.is_estimated = False
        return m

    broker.get_margin = _confirmed_margin  # type: ignore[method-assign]
    svc = ProposalApprovalService(broker)
    await svc.market_svc.sync_instruments(db_session)
    chain_meta = await svc.market_svc.get_option_chain_raw(db_session, "NIFTY")
    chain = await svc.market_svc.get_option_chain_raw(
        db_session, "NIFTY", expiry_date=chain_meta["available_expiries"][-1]
    )
    atm = min(chain["strikes"], key=lambda s: abs(Decimal(str(s["strike_price"])) - Decimal(str(chain["atm_strike"]))))
    ce = atm["CE"]
    ltp = Decimal(str(ce["ltp"]))

    live_settings = Settings(
        environment="test",
        trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
        live_execution_enabled=True,
        broker_adapter="angel_one",
        angel_static_ip="203.0.113.10",
        strategy_enforce_promotion_gate=False,
        ladder_enforce_live_gate=False,
    )
    orig_get_settings = cfg_mod.get_settings
    from app.strategies import promotion as promo_mod
    from app.strategies import scaling_ladder as ladder_mod

    app_svc_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    promo_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    ladder_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    try:
        # 1. With unverified compliance, R15 blocks while R09 passes (confirmed margin fetched)
        with pytest.raises(SafetyViolationError) as exc_unverified:
            await svc.create_proposal(
                db_session,
                user_id=user.id,
                trading_symbol=ce["trading_symbol"],
                stop_loss_price=ltp - Decimal("2.50"),
                target_price=ltp + Decimal("5.00"),
            )
        assert "R15_BROKER_KILL_SWITCH_COMPLIANCE" in str(exc_unverified.value)
        assert "R09_MARGIN_CHECK" not in str(exc_unverified.value)

        # 2. Attest compliance, then activate kill switch -> fails specifically on R15 with Kill Switch hint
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
                db_session, user_id=user.id, check_code=code, is_satisfied=True, evidence_note="Verified"
            )
        await activate_kill_switch(db_session, user_id=user.id, trigger_source="MANUAL", reason="Safety test")
        with pytest.raises(SafetyViolationError) as exc_ks:
            await svc.create_proposal(
                db_session,
                user_id=user.id,
                trading_symbol=ce["trading_symbol"],
                stop_loss_price=ltp - Decimal("2.50"),
                target_price=ltp + Decimal("5.00"),
            )
        assert "R15_BROKER_KILL_SWITCH_COMPLIANCE" in str(exc_ks.value)
        assert "Kill switch is ACTIVE" in str(exc_ks.value)
        assert "R09_MARGIN_CHECK" not in str(exc_ks.value)

        # 3. Deactivate kill switch -> single-leg LIVE proposal succeeds cleanly with confirmed margin
        await deactivate_kill_switch(db_session, user_id=user.id, reason="Safety check done")
        prop = await svc.create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=ce["trading_symbol"],
            stop_loss_price=ltp - Decimal("2.50"),
            target_price=ltp + Decimal("5.00"),
            analysis_snapshot={"expected_value_inr": "5000.00"},
        )
        assert prop.execution_mode == TradingMode.LIVE_APPROVAL_REQUIRED.value
        assert prop.margin_is_estimated is False
        assert prop.estimated_margin_inr > Decimal("0")
    finally:
        app_svc_mod.get_settings = orig_get_settings
        promo_mod.get_settings = orig_get_settings
        ladder_mod.get_settings = orig_get_settings
