"""Track-1 Group C regression tests: auth hardening, workers, CNC, WS.

Covers H-19/H-20/H-21, M-11..M-17, M-20..M-27, M-29, M-31..M-33 and the
cheap Lows (L-03/L-07/L-13/L-14/L-15/L-16 wiring) fixed in the debug phase.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pyotp
import pytest
from sqlalchemy import select

from app.auth.mfa_guard import verify_user_totp
from app.brokers.base import BrokerFunds, BrokerOrderResult, BrokerPositionItem, BrokerQuote, InstrumentSpec
from app.brokers.factory import assert_primed_credential_user, prime_broker_credentials_from_db
from app.compliance.service import attest_compliance_check, evaluate_live_compliance_gate
from app.core.config import DataProvenance, TradingMode, apply_runtime_overrides, get_settings
from app.core.exceptions import AuthenticationError, BrokerError, SafetyViolationError
from app.core.locks import clear_local_locks, try_acquire_lease
from app.core.security import CryptoVault, JWTManager, hash_password
from app.core.time_utils import utc_now
from app.equity_delivery.service import EquityDeliveryService
from app.market_data.ingestion.service import MarketDataService
from app.models.equity_delivery import DeliveryPosition, DeliverySignal
from app.models.market import Instrument
from app.models.risk import RiskProfile
from app.models.system import NotificationDelivery, NotificationEvent
from app.models.trading import BrokerOrder, Position
from app.models.user import EncryptedBrokerCredential, User, UserSession
from app.notifications.dispatcher import _deliver_one
from app.risk.kill_switch import get_or_create_risk_profile, record_daily_realized_pnl
from app.risk.state import compute_live_risk_state

PASSWORD = "StrongPassword#2026"


async def _seed_user(db, username: str, *, role: str = "TRADER", mfa: bool = False) -> tuple[User, str | None]:
    settings = get_settings()
    user = User(
        email=f"{username}@example.com",
        username=username,
        full_name=username.title(),
        password_hash=hash_password(PASSWORD),
        role=role,
        is_active=True,
        mfa_enabled=mfa,
    )
    db.add(user)
    await db.flush()
    secret = None
    if mfa:
        secret = pyotp.random_base32()
        vault = CryptoVault(settings.encryption_master_key)
        user.mfa_secret_encrypted = vault.encrypt_dict({"secret": secret}, aad=str(user.id))
    db.add(
        RiskProfile(
            user_id=user.id,
            capital_inr=Decimal("500000.00"),
            risk_per_trade_pct=Decimal("1.00"),
            max_risk_per_trade_pct=Decimal("1.50"),
            daily_loss_limit_pct=Decimal("3.00"),
            weekly_loss_limit_pct=Decimal("6.00"),
            max_simultaneous_positions=5,
            consecutive_loss_pause_count=3,
            max_open_exposure_pct=Decimal("40.00"),
        )
    )
    await db.commit()
    await db.refresh(user)
    return user, secret


def _code_at(secret: str, offset: int = 0) -> str:
    counter = int(time.time()) // 30 + offset
    return pyotp.TOTP(secret).at(counter * 30)


# ---------------------------------------------------------------- M-11/M-12


@pytest.mark.asyncio
async def test_totp_replay_and_lockout(db_session) -> None:
    user, secret = await _seed_user(db_session, "mfa_user", mfa=True)
    assert secret
    session_a = str(uuid.uuid4())
    code = _code_at(secret, 0)

    consumed = await verify_user_totp(db_session, user, secret, code, purpose="login", session_id=session_a)
    # Login replay of the same counter is rejected.
    with pytest.raises(AuthenticationError) as replay:
        await verify_user_totp(db_session, user, secret, code, purpose="login", session_id=str(uuid.uuid4()))
    assert replay.value.code == "MFA_CODE_REPLAYED"
    # Cross-session step-up replay is rejected.
    with pytest.raises(AuthenticationError) as cross:
        await verify_user_totp(db_session, user, secret, code, purpose="step_up", session_id=str(uuid.uuid4()))
    assert cross.value.code == "MFA_CODE_REPLAYED"
    # Same-session step-up reuse is idempotent and does not extend freshness.
    again = await verify_user_totp(db_session, user, secret, code, purpose="step_up", session_id=session_a)
    assert again == consumed
    # Counter regression (older code) is rejected.
    with pytest.raises(AuthenticationError) as regressed:
        await verify_user_totp(db_session, user, secret, _code_at(secret, -1), purpose="step_up", session_id=session_a)
    assert regressed.value.code == "MFA_CODE_REPLAYED"

    # Lockout after 5 failures: even a correct code is refused while locked.
    for _ in range(5):
        with pytest.raises(AuthenticationError):
            await verify_user_totp(db_session, user, secret, "000000", purpose="step_up", session_id=session_a)
    with pytest.raises(AuthenticationError) as locked:
        await verify_user_totp(db_session, user, secret, _code_at(secret, 1), purpose="step_up", session_id=session_a)
    assert locked.value.code == "MFA_LOCKED"


# ---------------------------------------------------------------- M-13/L-07


async def _seed_session(db, user: User, *, expires_at, created_at=None, revoked: bool = False) -> UserSession:
    sess = UserSession(
        id=uuid.uuid4(),
        user_id=user.id,
        family_id=f"fam-{uuid.uuid4().hex[:12]}",
        current_jti="jti-1",
        mfa_verified=True,
        mfa_verified_at=utc_now(),
        expires_at=expires_at,
        revoked_at=utc_now() if revoked else None,
    )
    if created_at is not None:
        sess.created_at = created_at
    db.add(sess)
    await db.commit()
    return sess


def _access_token(user: User, sess: UserSession) -> str:
    token, _ = JWTManager(get_settings()).create_access_token(
        user_id=str(user.id), role=user.role, session_id=str(sess.id), mfa_verified=True, mfa_verified_at=utc_now()
    )
    return token


@pytest.mark.asyncio
async def test_session_expiry_and_binding_enforced(client, db_session) -> None:
    user, _ = await _seed_user(db_session, "sess_user")
    expired = await _seed_session(db_session, user, expires_at=utc_now() - timedelta(hours=1))
    resp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {_access_token(user, expired)}"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "SESSION_EXPIRED"

    other, _ = await _seed_user(db_session, "other_user")
    foreign = await _seed_session(db_session, other, expires_at=utc_now() + timedelta(days=1))
    resp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {_access_token(user, foreign)}"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "SESSION_USER_MISMATCH"


@pytest.mark.asyncio
async def test_refresh_absolute_cap(client, db_session) -> None:
    user, _ = await _seed_user(db_session, "refresh_user")
    sess = await _seed_session(
        db_session,
        user,
        expires_at=utc_now() + timedelta(days=5),
        created_at=utc_now() - timedelta(days=31),
    )
    refresh_token, jti = JWTManager(get_settings()).create_refresh_token(
        user_id=str(user.id), role=user.role, session_id=str(sess.id), family_id=sess.family_id
    )
    sess.current_jti = jti
    await db_session.commit()
    resp = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "SESSION_EXPIRED"


def test_step_up_in_sensitive_rate_limit_bucket() -> None:
    from pathlib import Path

    main_src = Path("app/main.py").read_text()
    assert '"/api/v1/auth/mfa/step-up"' in main_src
    assert 'request.headers.get("x-mfa-code")' in main_src


# ---------------------------------------------------------------- M-15/M-14


@pytest.mark.asyncio
async def test_admin_creation_requires_fresh_mfa(client, db_session) -> None:
    admin, _ = await _seed_user(db_session, "root_admin", role="ADMIN", mfa=False)
    sess = await _seed_session(db_session, admin, expires_at=utc_now() + timedelta(days=1))
    headers = {"Authorization": f"Bearer {_access_token(admin, sess)}"}

    resp = await client.post(
        "/api/v1/auth/users",
        headers=headers,
        json={
            "email": "newadmin@example.com",
            "username": "newadmin",
            "full_name": "New Admin",
            "password": PASSWORD,
            "role": "ADMIN",
        },
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "MFA_SETUP_REQUIRED"

    resp = await client.post(
        "/api/v1/auth/users",
        headers=headers,
        json={
            "email": "trader2@example.com",
            "username": "trader2",
            "full_name": "Trader Two",
            "password": PASSWORD,
            "role": "TRADER",
        },
    )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_attest_requires_fresh_mfa_and_ipv4_validated(client, db_session) -> None:
    admin, secret = await _seed_user(db_session, "attest_admin", role="ADMIN", mfa=True)
    assert secret
    sess = await _seed_session(db_session, admin, expires_at=utc_now() + timedelta(days=1))
    # Stale MFA claim: session mfa_verified_at is fresh in _seed_session, so
    # age it beyond the 5-minute step-up TTL.
    sess.mfa_verified_at = utc_now() - timedelta(minutes=30)
    await db_session.commit()
    stale_token, _ = JWTManager(get_settings()).create_access_token(
        user_id=str(admin.id),
        role=admin.role,
        session_id=str(sess.id),
        mfa_verified=True,
        mfa_verified_at=utc_now() - timedelta(minutes=30),
    )
    resp = await client.post(
        "/api/v1/compliance/attest",
        headers={"Authorization": f"Bearer {stale_token}"},
        json={"check_code": "SELF_CODED_RETAIL_ATTESTED", "is_satisfied": True, "evidence_note": "self coded"},
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] in {"MFA_STEP_UP_REQUIRED", "MFA_STEP_UP_EXPIRED"}

    fresh_headers = {"Authorization": f"Bearer {_access_token(admin, sess)}", "X-MFA-Code": _code_at(secret, 0)}
    resp = await client.put(
        "/api/v1/compliance/broker-credentials",
        headers=fresh_headers,
        json={
            "api_key": "test-api-key",
            "client_id": "A12345",
            "password_or_pin": "1234",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "static_ip_registered": "999.1.1.1",
        },
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_attestation_expiry_and_egress_mismatch(db_session, monkeypatch) -> None:
    user, _ = await _seed_user(db_session, "gate_user")
    settings = get_settings()
    vault = CryptoVault(settings.encryption_master_key)
    db_session.add(
        EncryptedBrokerCredential(
            user_id=user.id,
            broker_name="angel_one",
            encrypted_payload=vault.encrypt_dict(
                {"api_key": "k", "client_id": "A1", "password": "p", "totp_secret": "JBSWY3DPEHPK3PXP"},
                aad=f"{user.id}:angel_one",
            ),
            static_ip_registered="45.33.32.156",
            is_active=True,
        )
    )
    await db_session.commit()

    async def _fake_egress() -> str:
        return "198.51.100.9"

    monkeypatch.setattr("app.compliance.service._fetch_egress_ipv4", _fake_egress)
    with pytest.raises(SafetyViolationError) as mismatch:
        await attest_compliance_check(
            db_session,
            user_id=user.id,
            check_code="STATIC_IP_WHITELISTED",
            is_satisfied=True,
            evidence_note="whitelisted",
        )
    assert mismatch.value.code == "STATIC_IP_EGRESS_MISMATCH"

    # Expired attestations block the gate even when marked satisfied.
    from app.compliance.service import ensure_compliance_rows

    rows = await ensure_compliance_rows(db_session, user.id)
    for row in rows:
        row.is_satisfied = True
        row.verified_at = utc_now() - timedelta(days=31)
    await db_session.commit()
    live_settings = get_settings().model_copy(
        update={
            "live_execution_enabled": True,
            "trading_mode": TradingMode.LIVE_APPROVAL_REQUIRED,
            "broker_adapter": "angel_one",
            "angel_static_ip": "45.33.32.156",
        }
    )
    ok, blockers, _ = await evaluate_live_compliance_gate(db_session, user.id, live_settings)
    assert ok is False
    assert any("expired" in b for b in blockers)


# ---------------------------------------------------------------- H-19


@pytest.mark.asyncio
async def test_factory_prime_single_operator(db_session) -> None:
    settings = get_settings()
    vault = CryptoVault(settings.encryption_master_key)
    user_a, _ = await _seed_user(db_session, "prime_a")
    user_b, _ = await _seed_user(db_session, "prime_b")
    for u in (user_a, user_b):
        db_session.add(
            EncryptedBrokerCredential(
                user_id=u.id,
                broker_name="angel_one",
                encrypted_payload=vault.encrypt_dict(
                    {"api_key": "k", "client_id": "A1", "password": "p", "totp_secret": "JBSWY3DPEHPK3PXP"},
                    aad=f"{u.id}:angel_one",
                ),
                static_ip_registered="203.0.113.10",
                is_active=True,
            )
        )
    await db_session.commit()

    # Ambiguous multi-user prime is refused.
    assert await prime_broker_credentials_from_db(db_session) is False
    # Per-user prime binds the session; the other user is refused.
    assert await prime_broker_credentials_from_db(db_session, user_id=user_a.id) is True
    assert_primed_credential_user(user_a.id)
    with pytest.raises(SafetyViolationError) as mismatch:
        assert_primed_credential_user(user_b.id)
    assert mismatch.value.code == "BROKER_USER_MISMATCH"


# ---------------------------------------------------------------- M-21/M-23


@pytest.mark.asyncio
async def test_position_lock_fail_closed_when_redis_down(monkeypatch) -> None:
    clear_local_locks()

    async def _no_redis():
        return None

    monkeypatch.setattr("app.core.locks.get_redis", _no_redis)
    monkeypatch.setattr("app.core.locks._redis_expected", lambda: True)
    assert await try_acquire_lease("lock:test", "owner", fail_closed=True) is False
    assert await try_acquire_lease("lock:test", "owner", fail_closed=False) is True
    clear_local_locks()


@pytest.mark.asyncio
async def test_dispatcher_cas_claim(db_session) -> None:
    event = NotificationEvent(
        user_id=None,
        event_type="TEST",
        severity="INFO",
        title="t",
        message="m",
        payload={},
        dedup_key=f"test-{uuid.uuid4().hex[:8]}",
    )
    db_session.add(event)
    await db_session.flush()
    delivery = NotificationDelivery(event_id=event.id, channel="telegram", status="SENDING", attempts=1)
    db_session.add(delivery)
    await db_session.commit()

    sends = 0

    class _Channel:
        async def send(self, ev, db=None):  # noqa: ANN001
            nonlocal sends
            sends += 1
            raise AssertionError("claimed delivery must not be sent again")

    result = await _deliver_one(db_session, delivery, event, _Channel(), pace=False)
    assert result.ok is False
    assert "already claimed" in (result.error or "")
    assert sends == 0


@pytest.mark.asyncio
async def test_shared_ops_bucket_blocks() -> None:
    from app.brokers.angel_one.rate_limiter import _OPS_BUCKETS, acquire_exchange_ops, clear_shared_rate_limiters

    clear_shared_rate_limiters()
    _OPS_BUCKETS.clear()
    await acquire_exchange_ops("NFO", ops_limit=1, max_wait_seconds=0.2)
    with pytest.raises(BrokerError) as blocked:
        await acquire_exchange_ops("NFO", ops_limit=1, max_wait_seconds=0.05)
    assert blocked.value.code == "OPS_LIMIT_EXCEEDED"
    clear_shared_rate_limiters()
    _OPS_BUCKETS.clear()


# ---------------------------------------------------------------- M-24


class _FakeBroker:
    adapter_name = "angel_one"

    def __init__(self, specs):
        self._specs = specs

    async def get_instruments(self):
        return self._specs


@pytest.mark.asyncio
async def test_scrip_master_sanity_guard(db_session) -> None:
    for i in range(200):
        db_session.add(
            Instrument(
                exchange="NFO",
                token=f"T{i}",
                trading_symbol=f"SYM{i}",
                underlying_name="NIFTY",
                instrument_type="OPTIDX",
                option_type="CE",
                lot_size=65,
                tick_size=Decimal("0.05"),
                freeze_quantity=1800,
                is_eligible_fno=True,
                is_active=True,
                raw_spec={"source": "angel_one"},
            )
        )
    await db_session.commit()
    svc = MarketDataService(_FakeBroker(specs=[]))  # type: ignore[arg-type]
    count = await svc.sync_instruments(db_session)
    assert count == 200
    assert svc.last_sync_summary.get("aborted_implausible_master") is True
    active = (await db_session.scalars(select(Instrument).where(Instrument.is_active.is_(True)))).all()
    assert len(active) == 200


# ---------------------------------------------------------------- M-16/M-17/M-20/L-03


@pytest.mark.asyncio
async def test_record_daily_basket_dedupe_and_upsert(db_session) -> None:
    user, _ = await _seed_user(db_session, "pnl_user")
    profile = await get_or_create_risk_profile(db_session, user.id)
    basket = uuid.uuid4()
    snap = await record_daily_realized_pnl(
        db_session,
        user_id=user.id,
        profile=profile,
        execution_mode="PAPER",
        realized_delta=Decimal("-100"),
        basket_id=basket,
    )
    snap = await record_daily_realized_pnl(
        db_session,
        user_id=user.id,
        profile=profile,
        execution_mode="PAPER",
        realized_delta=Decimal("-100"),
        basket_id=basket,
    )
    assert snap.realized_pnl_inr == Decimal("-200.00")
    assert snap.consecutive_losses == 1  # same basket counted once
    snap = await record_daily_realized_pnl(
        db_session,
        user_id=user.id,
        profile=profile,
        execution_mode="PAPER",
        realized_delta=Decimal("-50"),
        basket_id=uuid.uuid4(),
    )
    assert snap.consecutive_losses == 2
    snap = await record_daily_realized_pnl(
        db_session, user_id=user.id, profile=profile, execution_mode="PAPER", realized_delta=Decimal("10")
    )
    assert snap.consecutive_losses == 0


class _StateBroker:
    adapter_name = "angel_one"

    async def get_funds(self) -> BrokerFunds:
        return BrokerFunds(
            available_cash_inr=Decimal("90000"),
            utilized_margin_inr=Decimal("10000"),
            net_available_inr=Decimal("90000"),
        )

    async def get_positions(self) -> list[BrokerPositionItem]:
        return [
            BrokerPositionItem(
                exchange="NFO",
                trading_symbol="NIFTY26DEC24500CE",
                symbol_token="111",
                product_type="NRML",
                net_quantity=65,
                buy_avg_price=Decimal("100"),
                sell_avg_price=Decimal("0"),
                ltp=Decimal("23"),
                realized_pnl_inr=Decimal("-3000"),
                unrealized_pnl_inr=Decimal("-5000"),
            )
        ]

    async def get_quote(self, exchange, token, trading_symbol):  # noqa: ANN001
        return BrokerQuote(
            exchange=exchange,
            token=str(token),
            trading_symbol=trading_symbol,
            ltp=Decimal("24500"),
            quote_ts_utc=utc_now(),
            provenance=DataProvenance.LIVE,
        )


@pytest.mark.asyncio
async def test_live_risk_state_broker_cross_check(db_session) -> None:
    user, _ = await _seed_user(db_session, "state_user")
    profile = await get_or_create_risk_profile(db_session, user.id)
    db_session.add(
        Position(
            user_id=user.id,
            exchange="NFO",
            trading_symbol="NIFTY26DEC24500CE",
            symbol_token="111",
            underlying_name="NIFTY",
            side="BUY",
            quantity=65,
            average_entry_price=Decimal("100"),
            current_price=Decimal("23"),
            stop_loss_price=Decimal("50"),
            target_price=Decimal("200"),
            status="OPEN",
            unrealized_pnl_inr=Decimal("-5000"),
        )
    )
    await db_session.commit()
    state = await compute_live_risk_state(
        db_session, broker=_StateBroker(), user_id=user.id, execution_mode="LIVE_APPROVAL_REQUIRED", profile=profile  # type: ignore[arg-type]
    )
    # M-17: equity includes the negative MTM (90k + 10k - 5k).
    assert state.broker_equity_inr == Decimal("95000.00")
    # M-16: broker-book realized loss counts even with an empty snapshot.
    assert state.today_realized_pnl_inr == Decimal("-3000.00")


# ---------------------------------------------------------------- H-21/M-32/M-33


class _CncBroker:
    adapter_name = "angel_one"

    def __init__(self, *, ltp: str = "115", fresh: bool = True, reject: bool = False) -> None:
        self.ltp = Decimal(ltp)
        self.fresh = fresh
        self.reject = reject
        self.place_calls = 0

    async def get_quote(self, exchange, token, trading_symbol):  # noqa: ANN001
        return BrokerQuote(
            exchange=exchange,
            token=str(token),
            trading_symbol=trading_symbol,
            ltp=self.ltp,
            bid_price=self.ltp - Decimal("0.05"),
            ask_price=self.ltp + Decimal("0.05"),
            quote_ts_utc=utc_now() if self.fresh else utc_now() - timedelta(hours=1),
            provenance=DataProvenance.LIVE if self.fresh else DataProvenance.STALE,
        )

    async def get_instruments(self):  # noqa: ANN001
        return [
            InstrumentSpec(
                exchange="NSE",
                token="99926000",
                trading_symbol="NIFTY",
                underlying_name="NIFTY",
                instrument_type="INDEX",
                lot_size=65,
                tick_size=Decimal("0.05"),
                raw_spec={"source": "angel_one"},
            ),
            InstrumentSpec(
                exchange="NSE",
                token="2885",
                trading_symbol="RELIANCE-EQ",
                underlying_name="RELIANCE",
                instrument_type="EQ",
                lot_size=1,
                tick_size=Decimal("0.05"),
                raw_spec={"source": "angel_one"},
            ),
        ]

    async def place_order(self, req):  # noqa: ANN001
        self.place_calls += 1
        if self.reject:
            return BrokerOrderResult(accepted=False, broker_order_id=None, status="REJECTED", message="rejected")
        return BrokerOrderResult(accepted=True, broker_order_id=f"BRK-{self.place_calls}", status="OPEN", message="ok")


async def _seed_delivery_position(db, user: User, *, mode: str = "LIVE") -> DeliveryPosition:
    pos = DeliveryPosition(
        user_id=user.id,
        symbol="RELIANCE",
        trading_symbol="RELIANCE-EQ",
        exchange="NSE",
        symbol_token="2885",
        sector="Energy",
        horizon="SWING",
        mode=mode,
        product_type="DELIVERY",
        initial_qty=10,
        qty=10,
        avg_price=Decimal("100"),
        current_price=Decimal("100"),
        highest_price=Decimal("100"),
        atr_14=Decimal("2"),
        initial_stop_loss=Decimal("90"),
        stop_loss=Decimal("90"),
        trailing_sl=Decimal("90"),
        target_1=Decimal("110"),
        target_2=Decimal("130"),
        t1_hit=False,
        unrealized_pnl=Decimal("0"),
        realized_pnl=Decimal("0"),
        status="OPEN",
    )
    db.add(pos)
    await db.commit()
    await db.refresh(pos)
    return pos


@pytest.mark.asyncio
async def test_cnc_t1_single_submission_and_rearm(db_session) -> None:
    user, _ = await _seed_user(db_session, "cnc_user")
    user_id = user.id
    pos = await _seed_delivery_position(db_session, user)
    pos_id = pos.id
    broker = _CncBroker()
    svc = EquityDeliveryService(broker)  # type: ignore[arg-type]
    await svc.monitor_open_positions(db_session, user_id=user_id)
    await svc.monitor_open_positions(db_session, user_id=user_id)
    assert broker.place_calls == 1  # CAS claim blocks the duplicate T1 sell
    orders = (await db_session.scalars(select(BrokerOrder).where(BrokerOrder.user_id == user_id))).all()
    assert len(orders) == 1
    assert orders[0].idempotency_key == f"del-sell-t1-{pos_id}"
    pos = await db_session.scalar(select(DeliveryPosition).where(DeliveryPosition.id == pos_id))
    assert pos.t1_hit is True

    # Rejected T1 sell re-arms t1_hit so the booking retries next cycle.
    pos2 = await _seed_delivery_position(db_session, user)
    pos2_id = pos2.id
    rejecting = _CncBroker(reject=True)
    svc2 = EquityDeliveryService(rejecting)  # type: ignore[arg-type]
    await svc2.monitor_open_positions(db_session, user_id=user_id)
    pos2 = await db_session.scalar(select(DeliveryPosition).where(DeliveryPosition.id == pos2_id))
    assert pos2.t1_hit is False
    await svc2.monitor_open_positions(db_session, user_id=user_id)
    assert rejecting.place_calls >= 2


@pytest.mark.asyncio
async def test_cnc_monitor_skips_stale_quotes(db_session) -> None:
    user, _ = await _seed_user(db_session, "cnc_stale_user")
    user_id = user.id
    pos = await _seed_delivery_position(db_session, user)
    pos_id = pos.id
    broker = _CncBroker(ltp="80", fresh=False)  # below SL but stale
    svc = EquityDeliveryService(broker)  # type: ignore[arg-type]
    await svc.monitor_open_positions(db_session, user_id=user_id)
    pos = await db_session.scalar(select(DeliveryPosition).where(DeliveryPosition.id == pos_id))
    assert pos.status == "OPEN"
    assert broker.place_calls == 0
    assert pos.current_price == Decimal("100")


# ---------------------------------------------------------------- M-29/M-31


async def _seed_signal(db, user: User, *, entry: str = "100", created_at=None) -> DeliverySignal:
    sig = DeliverySignal(
        user_id=user.id,
        symbol="RELIANCE",
        trading_symbol="RELIANCE-EQ",
        exchange="NSE",
        symbol_token="2885",
        sector="Energy",
        horizon="SWING",
        ai_score=Decimal("80"),
        conviction="HIGH",
        entry_price=Decimal(entry),
        stop_loss=Decimal("90"),
        target_1=Decimal("115"),
        target_2=Decimal("130"),
        atr_14=Decimal("2"),
        suggested_qty=10,
        status="PENDING",
    )
    if created_at is not None:
        sig.created_at = created_at
    db.add(sig)
    await db.commit()
    await db.refresh(sig)
    return sig


@pytest.mark.asyncio
async def test_cnc_signal_expiry_and_drift(db_session, monkeypatch) -> None:
    user, _ = await _seed_user(db_session, "cnc_sig_user")
    stale_sig = await _seed_signal(db_session, user, created_at=utc_now() - timedelta(days=2))
    svc = EquityDeliveryService(_CncBroker())  # type: ignore[arg-type]
    with pytest.raises(SafetyViolationError) as expired:
        await svc.approve_signal(db_session, user_id=user.id, signal_id=stale_sig.id, mode="PAPER")
    assert expired.value.code == "SIGNAL_EXPIRED"

    # Drift: fresh quote 5% above entry on a live approval.
    sig = await _seed_signal(db_session, user)

    async def _gate_ok(db, user_id, settings=None):  # noqa: ANN001
        return True, [], []

    async def _ladder_ok(db, **kwargs):  # noqa: ANN001
        return None

    monkeypatch.setattr("app.equity_delivery.service.evaluate_live_compliance_gate", _gate_ok)
    monkeypatch.setattr("app.equity_delivery.service.resolve_live_ladder_lot_cap", _ladder_ok)
    monkeypatch.setattr(
        "app.equity_delivery.service.get_nse_market_status", lambda: SimpleNamespace(is_open=True)
    )
    apply_runtime_overrides(
        equity_delivery_live_enabled=True,
        trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
        live_execution_enabled=True,
    )
    try:
        svc2 = EquityDeliveryService(_CncBroker(ltp="105"))  # type: ignore[arg-type]
        with pytest.raises(SafetyViolationError) as drift:
            await svc2.approve_signal(db_session, user_id=user.id, signal_id=sig.id, mode="LIVE")
        assert drift.value.code == "SIGNAL_PRICE_DRIFT"
        await db_session.refresh(sig)
        assert sig.status == "EXPIRED"
    finally:
        apply_runtime_overrides(
            equity_delivery_live_enabled=False,
            trading_mode=TradingMode.OFFLINE,
            live_execution_enabled=False,
        )


# ---------------------------------------------------------------- M-25/M-27/H-20/M-22


@pytest.mark.asyncio
async def test_ws_session_validation_and_relay_origin(db_session) -> None:
    from app.websocket.hub import PROCESS_ORIGIN, _validate_ws_session, should_relay_ws_message

    user, _ = await _seed_user(db_session, "ws_user")
    sess = await _seed_session(db_session, user, expires_at=utc_now() + timedelta(days=1))
    # _validate_ws_session opens its own session factory (app DB), so only
    # the origin logic is asserted here; DB validation is covered by the
    # session-binding tests above through HTTP auth.
    assert should_relay_ws_message({"origin": PROCESS_ORIGIN}) is False
    assert should_relay_ws_message({"origin": "other-process"}) is True
    assert should_relay_ws_message({}) is True
    assert await _validate_ws_session(db_session, "not-a-uuid", str(sess.id)) is False
    assert await _validate_ws_session(db_session, str(user.id), str(sess.id)) is True


def test_delivery_worker_registered() -> None:
    import importlib
    import sys
    from pathlib import Path

    root_dir = Path(__file__).resolve().parents[3]
    if str(root_dir) not in sys.path:
        sys.path.insert(0, str(root_dir))
    celery_mod = importlib.import_module("workers.celery_app")
    for mod_name in celery_mod.celery_app.conf.include:
        importlib.import_module(mod_name)
    assert "workers.delivery.monitor_positions" in celery_mod.celery_app.tasks
    assert "monitor-delivery-positions-10s" in celery_mod.celery_app.conf.beat_schedule


@pytest.mark.asyncio
async def test_streamer_restarts_dead_socket(monkeypatch) -> None:
    from app.market_data.ingestion.streamer import AngelOneLiveStreamer

    streamer = AngelOneLiveStreamer()
    stopper = threading.Event()
    thread = threading.Thread(target=lambda: stopper.wait(5), daemon=True)
    thread.start()
    streamer._thread = thread
    streamer._connected = False
    streamer._disconnected_since_mono = time.monotonic() - 60
    streamer._last_start_attempt_mono = 0.0
    calls: list[str] = []

    async def _fake_stop(*, shutdown: bool = True) -> None:
        calls.append("stop")

    async def _fake_start(broker) -> None:  # noqa: ANN001
        calls.append("start")

    monkeypatch.setattr(streamer, "stop", _fake_stop)
    monkeypatch.setattr(streamer, "start", _fake_start)
    await streamer.ensure_running(SimpleNamespace())  # type: ignore[arg-type]
    stopper.set()
    assert calls == ["stop", "start"]


@pytest.mark.asyncio
async def test_angel_single_flight_refresh(monkeypatch) -> None:
    from app.brokers.angel_one.client import AngelOneAdapter

    adapter = AngelOneAdapter(get_settings())
    adapter._jwt_token = "fresh-token"

    async def _fail_refresh() -> bool:
        raise AssertionError("refresh must be coalesced when token already rotated")

    monkeypatch.setattr(adapter, "refresh_session", _fail_refresh)
    await adapter._refresh_session_single_flight("stale-token")
    await adapter.aclose()
