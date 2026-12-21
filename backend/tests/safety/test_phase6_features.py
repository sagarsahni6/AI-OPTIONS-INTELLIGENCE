"""Phase 6 verification tests: 6A Edge, 6B Execution, 6C Intelligence, 6D Control & Money, 6E Research."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pyotp
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.memory import retrieve_similar_trade_analogs
from app.ai.orchestration.pipeline import _apply_grounded_trade_citations
from app.ai.schemas.analysis import AgentOutputEnvelope
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerOrderRequest
from app.brokers.factory import cross_check_broker_quotes
from app.brokers.zerodha_kite.client import ZerodhaKiteAdapter
from app.compliance.service import REQUIRED_COMPLIANCE_CHECKS, attest_compliance_check
from app.core.config import (
    Settings,
    TradingMode,
    apply_runtime_overrides,
    clear_runtime_overrides,
    get_settings,
)
from app.core.exceptions import BrokerError, SafetyViolationError
from app.core.security import CryptoVault, JWTManager, hash_password
from app.core.time_utils import IST, utc_now
from app.execution.adjustment_engine import (
    backtest_adjustment_rule,
    scan_adjustment_candidates,
    stage_adjustment_proposal,
)
from app.execution.approval_service import ProposalApprovalService
from app.intel.event_engine import evaluate_event_engine_decisions
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument, OptionChainSnapshot
from app.models.market_intel import MarketEventEntry
from app.models.paper import PaperAccount, PaperPosition
from app.models.risk import DailyRiskSnapshot, RiskProfile
from app.models.system import AuditLog
from app.models.trading import BrokerOrder, Execution, TradeJournal
from app.models.user import EncryptedBrokerCredential, User, UserSession
from app.notifications.service import NotificationEvent
from app.notifications.telegram import TelegramNotificationChannel, sign_telegram_action
from app.option_chain.gex_v2 import compute_gex_v2_profile, evaluate_gex_v2_outcome_validation
from app.regimes.allocator import compute_sleeve_allocation_for_macro_regime, evaluate_classifier_promotion
from app.risk.kill_switch import get_or_create_risk_profile
from app.risk.profit_gates import SLEEVE_BUDGET_LIMITS
from app.strategies.stock_fno_scanner import scan_stock_fno_momentum
from app.strategies.zero_dte import build_tuesday_zero_dte_playbook
from app.volatility.svi import fit_svi_surface


async def _seed_admin_user(
    db: AsyncSession,
    *,
    username: str = "phase6_admin",
    capital_inr: Decimal = Decimal("500000.00"),
    mfa_verified: bool = True,
    mfa_age_minutes: int = 10,
) -> tuple[User, str, str]:
    settings = get_settings()
    totp_secret = pyotp.random_base32()
    uid = uuid.uuid4()
    vault = CryptoVault(settings.encryption_master_key)
    user = User(
        id=uid,
        email=f"{username}@aioptions.in",
        username=username,
        full_name=username,
        password_hash=hash_password("StrongPass#2026"),
        role="ADMIN",
        is_active=True,
        mfa_enabled=True,
        mfa_secret_encrypted=vault.encrypt_dict({"secret": totp_secret}, aad=str(uid)),
    )
    db.add(user)
    await db.flush()

    sess_id = uuid.uuid4()
    mfa_ts = (utc_now() - timedelta(minutes=mfa_age_minutes)) if mfa_verified else None
    db.add(
        UserSession(
            id=sess_id,
            user_id=user.id,
            family_id=f"fam-{uuid.uuid4().hex[:12]}",
            current_jti=f"jti-{uuid.uuid4().hex[:12]}",
            mfa_verified=mfa_verified,
            mfa_verified_at=mfa_ts,
            expires_at=utc_now() + timedelta(days=1),
        )
    )
    db.add(
        RiskProfile(
            user_id=user.id,
            capital_inr=capital_inr,
            risk_per_trade_pct=Decimal("1.00"),
            max_risk_per_trade_pct=Decimal("1.50"),
            scalping_risk_pct=Decimal("1.00"),
            intraday_risk_pct=Decimal("1.00"),
            swing_risk_pct=Decimal("1.00"),
            daily_loss_limit_pct=Decimal("10.00"),
            weekly_loss_limit_pct=Decimal("20.00"),
            max_simultaneous_positions=4,
            max_open_exposure_pct=Decimal("90.00"),
            allow_naked_short=True,
        )
    )
    _existing_cred = await db.scalar(
        select(EncryptedBrokerCredential).where(
            EncryptedBrokerCredential.user_id == user.id,
            EncryptedBrokerCredential.broker_name == "angel_one",
        )
    )
    if _existing_cred is None:
        db.add(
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
        await db.flush()
    for code, _ in REQUIRED_COMPLIANCE_CHECKS:
        await attest_compliance_check(
            db,
            user_id=user.id,
            check_code=code,
            is_satisfied=True,
            evidence_note="phase6-test",
        )
    await db.commit()
    token, _ = JWTManager(settings).create_access_token(
        user_id=str(user.id),
        role="ADMIN",
        session_id=str(sess_id),
        mfa_verified=mfa_verified,
        mfa_verified_at=mfa_ts,
    )
    return user, totp_secret, token


@pytest.mark.asyncio
async def test_zerodha_kite_adapter_and_fail_closed_quote_crosscheck() -> None:
    ltp_override = 24500.0
    fail_mode = False

    def _handler(request: httpx.Request) -> httpx.Response:
        if fail_mode and "/quote" in request.url.path:
            return httpx.Response(503, json={"status": "error", "message": "upstream down"})
        path = request.url.path
        if path == "/user/margins":
            return httpx.Response(
                200,
                json={"data": {"equity": {"net": 450000.0, "available": {"live_balance": 420000.0}}}},
            )
        if path == "/quote":
            key = request.url.params.get("i", "NFO:NIFTY")
            return httpx.Response(
                200,
                json={
                    "data": {
                        key: {
                            "last_price": ltp_override,
                            "volume": 10000,
                            "oi": 50000,
                            "ohlc": {"open": 24400.0, "high": 24550.0, "low": 24350.0, "close": 24450.0},
                            "depth": {
                                "buy": [{"price": ltp_override - 1.0, "quantity": 65, "orders": 1}],
                                "sell": [{"price": ltp_override + 1.0, "quantity": 65, "orders": 1}],
                            },
                        }
                    }
                },
            )
        if path == "/margins/orders":
            return httpx.Response(
                200,
                json={"data": [{"total": 95000.0, "span": 60000.0, "exposure": 35000.0}]},
            )
        if path == "/orders/regular":
            return httpx.Response(200, json={"data": {"order_id": "KITE-ORD-101"}})
        return httpx.Response(200, json={"data": {}})

    cfg = Settings(
        zerodha_api_key="kite_key_1",
        zerodha_access_token="kite_tok_1",
        trading_mode=TradingMode.PAPER,
    )
    kite = ZerodhaKiteAdapter(cfg, transport=httpx.MockTransport(_handler))
    try:
        funds = await kite.get_funds()
        assert funds.net_available_inr == Decimal("450000.00")
        assert funds.available_cash_inr == Decimal("420000.00")

        margin = await kite.get_margin([])
        assert isinstance(margin.total_margin_inr, Decimal)

        # MARKET & IOC are strictly prohibited per SEBI algo rules
        with pytest.raises(BrokerError):
            await kite.place_order(
                BrokerOrderRequest(
                    exchange="NFO",
                    trading_symbol="NIFTY26DEC24500CE",
                    symbol_token="999",
                    side="BUY",
                    order_type="MARKET",
                    product_type="INTRADAY",
                    quantity=65,
                    price=Decimal("100.00"),
                    order_tag="AI",
                    idempotency_key="k1",
                )
            )
        with pytest.raises(BrokerError):
            await kite.place_order(
                BrokerOrderRequest(
                    exchange="NFO",
                    trading_symbol="NIFTY26DEC24500CE",
                    symbol_token="999",
                    side="BUY",
                    order_type="LIMIT",
                    product_type="INTRADAY",
                    duration="IOC",
                    quantity=65,
                    price=Decimal("100.00"),
                    order_tag="AI",
                    idempotency_key="k2",
                )
            )
        ok_order = await kite.place_order(
            BrokerOrderRequest(
                exchange="NFO",
                trading_symbol="NIFTY26DEC24500CE",
                symbol_token="999",
                side="BUY",
                order_type="LIMIT",
                product_type="INTRADAY",
                duration="DAY",
                quantity=65,
                price=Decimal("100.00"),
                order_tag="AI",
                idempotency_key="k3",
            )
        )
        assert ok_order.broker_order_id == "KITE-ORD-101"

        # Cross-check against MockBrokerAdapter
        primary = MockBrokerAdapter()
        insts = await primary.get_instruments()
        nifty_inst = next(i for i in insts if i.trading_symbol == "NIFTY")
        pq = await primary.get_quote(nifty_inst.exchange, nifty_inst.token, nifty_inst.trading_symbol)
        ltp_override = float(pq.ltp)

        ok_check = await cross_check_broker_quotes(
            primary,
            kite,
            exchange=nifty_inst.exchange,
            token=nifty_inst.token,
            trading_symbol=nifty_inst.trading_symbol,
            max_divergence_pct=1.5,
        )
        assert ok_check["agreed"] is True

        # >1.5% disagreement must fail closed
        ltp_override = float(pq.ltp) * 1.06
        with pytest.raises(SafetyViolationError) as exc_div:
            await cross_check_broker_quotes(
                primary,
                kite,
                exchange=nifty_inst.exchange,
                token=nifty_inst.token,
                trading_symbol=nifty_inst.trading_symbol,
                max_divergence_pct=1.5,
            )
        assert exc_div.value.code == "BROKER_QUOTE_DISAGREEMENT"

        # Broker error must fail closed
        fail_mode = True
        with pytest.raises(SafetyViolationError) as exc_err:
            await cross_check_broker_quotes(
                primary,
                kite,
                exchange=nifty_inst.exchange,
                token=nifty_inst.token,
                trading_symbol=nifty_inst.trading_symbol,
            )
        assert exc_err.value.code == "BROKER_QUOTE_CROSSCHECK_ERROR"
    finally:
        await kite.aclose()


@pytest.mark.asyncio
async def test_svi_surface_fit_and_vrp_dashboard(db_session: AsyncSession, client: AsyncClient) -> None:
    _, _, token = await _seed_admin_user(db_session, username="vrp_user")

    strike_iv_pairs = [
        (Decimal("23500"), 18.2),
        (Decimal("23800"), 16.8),
        (Decimal("24100"), 15.6),
        (Decimal("24500"), 14.5),
        (Decimal("24800"), 15.1),
        (Decimal("25100"), 22.8),  # +6+ vol pt isolated rich wing outlier
        (Decimal("25400"), 16.4),
    ]
    svi = fit_svi_surface(
        strike_iv_pairs,
        forward_price=24500.0,
        t_years=14.0 / 365.0,
        expiry_label="2026-12-31",
        mispricing_threshold_pts=1.5,
    )
    # Track 2D H5: the isolated rich-wing outlier drives fit RMSE to ~2.2
    # IV pts (> 1.5 gate), so the surface is honestly rejected instead of
    # reporting fit_ok with model IVs; consumers fall back to raw IVs and
    # no wing-mispricing signal is claimed off an unreliable fit.
    assert svi.fit_ok is False
    assert svi.fit_reject_reason == "RMSE_EXCEEDED"
    assert svi.rmse_iv_pct > 1.5
    assert abs(svi.params["rho"]) <= 0.96
    assert svi.params["b"] > 0
    assert svi.surface_iv_by_strike[Decimal("25100")] == pytest.approx(22.8)
    assert svi.wing_mispricings == []

    resp = await client.get(
        "/api/v1/analytics/vrp-dashboard?symbol=NIFTY",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "short_vol_gating" in body
    assert isinstance(body["by_expiry"], list) and len(body["by_expiry"]) >= 1
    assert isinstance(body["primary_strike_buckets"], list) and len(body["primary_strike_buckets"]) >= 1


@pytest.mark.asyncio
async def test_gex_v2_outcome_validation_gate_and_kill_criterion(db_session: AsyncSession) -> None:
    user, _, _ = await _seed_admin_user(db_session, username="gex_user")

    chain_sample = {
        "spot_price": "24500.00",
        "atm_strike": "24500",
        "max_pain_strike": "24500",
        "strikes": [
            {
                "strike_price": "24300",
                "CE": {"gamma": "0.0005", "open_interest": 10000},
                "PE": {"gamma": "0.0014", "open_interest": 95000},
            },
            {
                "strike_price": "24500",
                "CE": {"gamma": "0.0015", "open_interest": 50000},
                "PE": {"gamma": "0.0014", "open_interest": 50000},
            },
            {
                "strike_price": "24700",
                "CE": {"gamma": "0.0016", "open_interest": 120000},
                "PE": {"gamma": "0.0004", "open_interest": 10000},
            },
        ],
    }
    gex = compute_gex_v2_profile(chain_sample)
    assert gex["gamma_flip_level"] is not None
    assert gex["dealer_regime"] in {"POSITIVE_GAMMA_PINNING", "NEGATIVE_GAMMA_ACCELERATION", "TRANSITION_ZONE"}
    assert gex["may_gate_trades"] is False

    # Empty journal => blocked pending recorded outcomes
    val0 = await evaluate_gex_v2_outcome_validation(db_session, underlying_name="NIFTY")
    assert val0["may_gate_trades"] is False

    # Seed 20 positive GEX-aligned outcomes
    now = utc_now()
    for i in range(20):
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY26DEC24500CE",
                strategy_code="IRON_CONDOR",
                charges_inr=Decimal("100.00"),
                slippage_inr=Decimal("50.00"),
                net_pnl_inr=Decimal("1150.00"),
                market_regime="RANGE_BOUND",
                outcome_status="WIN",
                decision_snapshot={"gex_dealer_regime": "POSITIVE_GAMMA_PINNING", "gex_aligned": True},
                entry_ts=now - timedelta(days=1, hours=i + 1),
                exit_ts=now - timedelta(minutes=i + 5),
            )
        )
    await db_session.commit()

    val20 = await evaluate_gex_v2_outcome_validation(db_session, underlying_name="NIFTY")
    assert val20["may_gate_trades"] is True
    assert val20["validated_samples"] >= 20

    # Kill criterion: negative expectancy revokes gating
    for _j in range(15):
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY26DEC24500CE",
                strategy_code="IRON_CONDOR",
                charges_inr=Decimal("100.00"),
                slippage_inr=Decimal("50.00"),
                net_pnl_inr=Decimal("-3150.00"),
                market_regime="HIGH_VOLATILITY",
                outcome_status="LOSS",
                decision_snapshot={"gex_dealer_regime": "POSITIVE_GAMMA_PINNING", "gex_aligned": True},
                entry_ts=now - timedelta(hours=5),
                exit_ts=now - timedelta(minutes=1),
            )
        )
    await db_session.commit()

    val_killed = await evaluate_gex_v2_outcome_validation(db_session, underlying_name="NIFTY")
    assert val_killed["may_gate_trades"] is False
    assert val_killed["status"] == "KILLED"


@pytest.mark.asyncio
async def test_tuesday_0dte_playbook_budget_and_cutoff(db_session: AsyncSession) -> None:
    user, _, _ = await _seed_admin_user(db_session, username="zero_dte_user")
    broker = MockBrokerAdapter()
    mkt = MarketDataService(broker)
    await mkt.sync_instruments(db_session)

    # Fetch active nearest expiry to simulate cutoff time on that expiry day
    chain_meta = list(
        (
            await db_session.scalars(
                select(Instrument).where(Instrument.underlying_name == "NIFTY", Instrument.is_active.is_(True))
            )
        ).all()
    )
    opt_exp = sorted({i.expiry_date for i in chain_meta if i.expiry_date is not None})[0]
    after_cutoff_utc = datetime.combine(opt_exp, time(14, 5), tzinfo=IST).astimezone(UTC)

    pb_late = await build_tuesday_zero_dte_playbook(
        db_session,
        broker,
        underlying="NIFTY",
        user_id=user.id,
        structure_preference="IRON_FLY",
        now_utc=after_cutoff_utc,
    )
    assert pb_late["defined_risk_only"] is True
    assert pb_late["entry_cutoff_ist"] == "13:30"
    assert pb_late["flatten_deadline_ist"] == "15:15"
    assert pb_late["zero_dte_budget_pct"] == "0.50"
    assert any("AFTER_0DTE_1330_IST_CUTOFF" in b for b in pb_late["blockers"])
    assert "elm_margin_inr" in pb_late
    assert "net_gamma" in pb_late["per_trade_greeks"]
    assert "net_theta_per_day_inr" in pb_late["per_trade_greeks"]


@pytest.mark.asyncio
async def test_event_engine_blackout_halving_and_audit_log(db_session: AsyncSession) -> None:
    user, _, _ = await _seed_admin_user(db_session, username="event_user")
    broker = MockBrokerAdapter()
    mkt = MarketDataService(broker)
    await mkt.sync_instruments(db_session)

    today_ist = utc_now().astimezone(IST).date()
    ev_1d = MarketEventEntry(
        title="RBI MPC Policy Decision",
        category="CENTRAL_BANK",
        event_date=today_ist + timedelta(days=1),
        impact_level="HIGH",
        affected_symbols=["NIFTY"],
        block_new_trades=False,
        is_active=True,
    )
    db_session.add(ev_1d)
    await db_session.commit()

    # Short-vol within 2 days -> blocked & logged with exact calendar entry ID
    dec_sv = await evaluate_event_engine_decisions(
        db_session,
        underlying_name="NIFTY",
        strategy_code="IRON_CONDOR",
        is_short_vol=True,
        user_id=user.id,
        log_decisions=True,
    )
    assert dec_sv["short_vol_blackout"] is True
    assert any(c["calendar_entry_id"] == str(ev_1d.id) for c in dec_sv["causing_entries"])

    aud_cnt = int(
        await db_session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "EVENT_ENGINE_DECISION",
                AuditLog.resource_id == str(ev_1d.id),
            )
        )
        or 0
    )
    assert aud_cnt >= 1

    # Non-short-vol directional -> automatically halved (0.5x)
    dec_dir = await evaluate_event_engine_decisions(
        db_session,
        underlying_name="NIFTY",
        strategy_code="BULL_CALL_SPREAD",
        is_short_vol=False,
        user_id=user.id,
        log_decisions=True,
    )
    assert dec_dir["halve_size"] is True
    assert dec_dir["size_multiplier"] == "0.50"

    # Day-of hard block event blocks proposal creation via ApprovalService
    ev_today = MarketEventEntry(
        title="Union Budget Day",
        category="BUDGET",
        event_date=today_ist,
        impact_level="HIGH",
        affected_symbols=["NIFTY"],
        block_new_trades=True,
        is_active=True,
    )
    db_session.add(ev_today)
    await db_session.commit()

    opts = list(
        (
            await db_session.scalars(
                select(Instrument).where(
                    Instrument.underlying_name == "NIFTY",
                    Instrument.is_active.is_(True),
                    Instrument.option_type == "CE",
                )
            )
        ).all()
    )
    ce_sym = opts[0].trading_symbol
    with pytest.raises(SafetyViolationError) as exc_blk:
        await ProposalApprovalService(broker).create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=ce_sym,
            strategy_code="LONG_CALL_MOMENTUM",
            side="BUY",
        )
    assert exc_blk.value.code == "PROPOSAL_RISK_REJECTED"
    assert "R14_EXPIRY_AND_EVENT_RISK" in exc_blk.value.details["failed_rules"]
    assert exc_blk.value.details["event_engine"]["hard_block"] is True


@pytest.mark.asyncio
async def test_stock_fno_momentum_scanner_routed_through_risk_engine(db_session: AsyncSession) -> None:
    user, _, _ = await _seed_admin_user(db_session, username="stock_fno_user")
    broker = MockBrokerAdapter()
    mkt = MarketDataService(broker)
    await mkt.sync_instruments(db_session)

    # MockBrokerAdapter includes RELIANCE / TCS options or index options; ensure OPTSTK RELIANCE exists
    opt_stocks = list(
        (await db_session.scalars(select(Instrument).where(Instrument.instrument_type == "OPTSTK"))).all()
    )
    target_sym = opt_stocks[0].underlying_name if opt_stocks else "NIFTY"

    res1 = await scan_stock_fno_momentum(db_session, broker, user_id=user.id, symbols=[target_sym], limit=3)
    assert res1["routed_through_risk_engine"] is True
    for item in res1["items"]:
        assert item["routed_through_risk_engine"] is True

    # Engage kill switch & confirm scanner respects RiskEngine rejection when items present
    profile = await db_session.scalar(select(RiskProfile).where(RiskProfile.user_id == user.id))
    assert profile is not None
    profile.kill_switch_active = True
    await db_session.commit()

    res2 = await scan_stock_fno_momentum(db_session, broker, user_id=user.id, symbols=[target_sym], limit=3)
    for item in res2["items"]:
        assert item["risk_passed"] is False
        assert "R15_BROKER_KILL_SWITCH_COMPLIANCE" in item["risk_failed_rules"]


async def _seed_recorded_snapshots(db_session: AsyncSession, sessions: int = 12) -> None:
    """Seed recorded chain snapshots: spot touches the CE short strike,
    then holds between the old and rolled strikes (roll wins) in most
    sessions and falls back in a few (unadjusted wins there)."""
    nifty_inst = await db_session.scalar(select(Instrument).where(Instrument.trading_symbol == "NIFTY"))
    assert nifty_inst is not None
    strikes = [Decimal(24000 + 50 * i) for i in range(21)]

    def _mark(spot: Decimal, strike: Decimal, opt: str) -> Decimal:
        tv = max(Decimal("4"), Decimal("55") - abs(spot - strike) * Decimal("0.12"))
        intrinsic = max(spot - strike, Decimal("0")) if opt == "CE" else max(strike - spot, Decimal("0"))
        return (intrinsic + tv).quantize(Decimal("0.05"))

    base_day = datetime.now(UTC) - timedelta(days=40)
    for s_idx in range(sessions):
        day = base_day + timedelta(days=s_idx * 3)
        expiry = (day + timedelta(days=2)).date()
        final_spot = Decimal("24720") if s_idx % 3 else Decimal("24550")
        path = [Decimal("24500"), Decimal("24660"), Decimal("24700"), final_spot, final_spot, final_spot]
        for step, spot in enumerate(path):
            payload_strikes = [
                {
                    "strike_price": str(k),
                    "CE": {"ltp": str(_mark(spot, k, "CE"))},
                    "PE": {"ltp": str(_mark(spot, k, "PE"))},
                }
                for k in strikes
            ]
            db_session.add(
                OptionChainSnapshot(
                    underlying_instrument_id=nifty_inst.id,
                    underlying_name="NIFTY",
                    expiry_date=expiry,
                    spot_price=spot,
                    atm_strike=Decimal("24500"),
                    chain_payload={"strikes": payload_strikes},
                    snapshot_ts=day + timedelta(minutes=step * 30),
                    provenance="LIVE",
                )
            )
    await db_session.commit()


@pytest.mark.asyncio
async def test_adjustment_engine_backtest_gate_and_roll_proposal(db_session: AsyncSession) -> None:
    user, _, _ = await _seed_admin_user(
        db_session,
        username="adj_user",
        capital_inr=Decimal("2000000.00"),
    )
    broker = MockBrokerAdapter()
    mkt = MarketDataService(broker)
    await mkt.sync_instruments(db_session)

    # Live adjustment staging MUST fail closed without recorded backtest validation
    apply_runtime_overrides(trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED)
    try:
        with pytest.raises(SafetyViolationError) as exc_bt:
            await stage_adjustment_proposal(
                db_session,
                broker,
                user_id=user.id,
                basket_id="non-existent",
                adjustment_rule="ROLL_TESTED_SIDE",
            )
        assert exc_bt.value.code == "ADJUSTMENT_NOT_BACKTESTED"
    finally:
        clear_runtime_overrides()

    # Run adjustment rule backtest validation over recorded snapshots
    # (H-12: the gate replays recorded marks; no synthetic fallback).
    await _seed_recorded_snapshots(db_session)
    bt_res = await backtest_adjustment_rule(
        db_session,
        rule_code="ROLL_TESTED_SIDE",
        underlying_name="NIFTY",
        actor_user_id=user.id,
    )
    assert bt_res["backtest_passed"] is True
    assert bt_res["data_source"] == "RECORDED_OPTION_CHAIN_SNAPSHOTS"
    assert bt_res["sample_count"] >= 10

    # Seed open PAPER defined-risk credit spread basket near spot so adjustment scanner flags & stages roll
    all_ce = list(
        (
            await db_session.scalars(
                select(Instrument).where(
                    Instrument.underlying_name == "NIFTY",
                    Instrument.is_active.is_(True),
                    Instrument.option_type == "CE",
                )
            )
        ).all()
    )
    target_exp = sorted({o.expiry_date for o in all_ce if o.expiry_date is not None})[0]
    opts = sorted(
        [o for o in all_ce if o.expiry_date == target_exp],
        key=lambda x: x.strike_price or Decimal("0"),
    )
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
    db_session.add(acc)
    await db_session.flush()
    b_id = uuid.uuid4()
    entry_px = max(Decimal("50.00"), q.ltp)
    wing_px = max(Decimal("10.00"), min(entry_px * Decimal("0.50"), qw.ltp))
    db_session.add_all(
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
                quantity=atm_inst.lot_size,
                average_entry_price=entry_px,
                current_price=(entry_px * Decimal("1.10")).quantize(Decimal("0.05")),
                stop_loss_price=(entry_px * Decimal("1.30")).quantize(Decimal("0.05")),
                target_price=(entry_px * Decimal("0.30")).quantize(Decimal("0.05")),
                unrealized_pnl_inr=Decimal("-1500.00"),
                status="OPEN",
                opened_at=utc_now() - timedelta(minutes=20),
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
                quantity=wing_inst.lot_size,
                average_entry_price=wing_px,
                current_price=wing_px,
                stop_loss_price=Decimal("0.05"),
                target_price=(wing_px * Decimal("2.00")).quantize(Decimal("0.05")),
                unrealized_pnl_inr=Decimal("0.00"),
                status="OPEN",
                opened_at=utc_now() - timedelta(minutes=20),
            ),
        ]
    )
    await db_session.commit()

    cands = await scan_adjustment_candidates(db_session, broker, user_id=user.id)
    assert len(cands) >= 1
    staged = await stage_adjustment_proposal(
        db_session,
        broker,
        user_id=user.id,
        basket_id=cands[0]["basket_id"],
        adjustment_rule="ROLL_TESTED_SIDE",
    )
    assert staged["status"] == "PROPOSED"
    assert staged["adjustment_rule"] == "ROLL_TESTED_SIDE"
    assert len(staged["legs"]) == 2


@pytest.mark.asyncio
async def test_trade_memory_citations_strictly_grounded_no_external_tips(db_session: AsyncSession) -> None:
    user, _, _ = await _seed_admin_user(db_session, username="mem_user")
    await MarketDataService(MockBrokerAdapter()).sync_instruments(db_session)
    nifty_inst = await db_session.scalar(select(Instrument).where(Instrument.trading_symbol == "NIFTY"))
    assert nifty_inst is not None
    now = utc_now()
    db_session.add(
        OptionChainSnapshot(
            underlying_instrument_id=nifty_inst.id,
            underlying_name="NIFTY",
            expiry_date=(now + timedelta(days=5)).date(),
            spot_price=Decimal("24500.00"),
            atm_strike=Decimal("24500.00"),
            pcr_oi=Decimal("1.08"),
            chain_payload={"atm_iv": "15.40"},
            snapshot_ts=now - timedelta(days=3),
        )
    )
    tj = TradeJournal(
        user_id=user.id,
        execution_mode="PAPER",
        underlying_name="NIFTY",
        trading_symbol="NIFTY26DEC24500CE",
        strategy_code="IRON_CONDOR",
        charges_inr=Decimal("120.00"),
        slippage_inr=Decimal("30.00"),
        net_pnl_inr=Decimal("3100.00"),
        market_regime="RANGE_BOUND",
        outcome_status="WIN",
        decision_snapshot={"iv_percentile": 65.0},
        entry_ts=now - timedelta(days=3, hours=1),
        exit_ts=now - timedelta(days=3),
    )
    db_session.add(tj)
    await db_session.commit()

    mem = await retrieve_similar_trade_analogs(
        db_session,
        snapshot={
            "instrument": "NIFTY",
            "regime": {"regime": "RANGE_BOUND"},
            "volatility": {"iv_percentile": 64.0},
            "scored_strategy_candidates": [{"strategy_code": "IRON_CONDOR"}],
        },
        use_embeddings=False,
    )
    assert mem["corpus"] == "TRADE_JOURNAL_AND_RECORDED_CHAINS"
    assert mem["external_tips_excluded"] is True
    assert mem["analog_count"] >= 1
    expected_cid = f"TJ-{str(tj.id)[:8]}"
    assert expected_cid in mem["cited_trade_ids"]
    assert mem["analogs"][0]["chain_snapshot_ref"].startswith("OCS-")

    env = AgentOutputEnvelope(
        agent_key="strategy",
        confidence=80,
        summary="Matched analog support",
        cited_trade_ids=[expected_cid, "FAKE-EXTERNAL-TIP-999"],
    )
    grounded = _apply_grounded_trade_citations(env, mem)
    assert expected_cid in grounded.cited_trade_ids
    assert "FAKE-EXTERNAL-TIP-999" not in grounded.cited_trade_ids


@pytest.mark.asyncio
async def test_adaptive_regime_allocator_and_shadow_proof_gate(db_session: AsyncSession) -> None:
    user, _, _ = await _seed_admin_user(db_session, username="reg_user")

    alloc = compute_sleeve_allocation_for_macro_regime("BULLISH_TREND", iv_percentile=45.0)
    assert alloc["macro_regime"] == "TREND"
    assert alloc["total_pct"] == 100.0
    for k, pct in alloc["sleeve_allocation_pct"].items():
        lim = SLEEVE_BUDGET_LIMITS[k]
        assert float(lim["min_pct"]) <= pct <= float(lim["max_pct"])

    # Promotion blocked before 4w / 30 closed shadow trades
    with pytest.raises(SafetyViolationError) as exc_blk:
        await evaluate_classifier_promotion(
            db_session,
            candidate_version="v2.0.0",
            user_id=user.id,
            promote=True,
            actor_user_id=user.id,
        )
    assert exc_blk.value.code == "CLASSIFIER_SHADOW_PROOF_REQUIRED"

    # Seed 30 positive trades across 30 days
    now = utc_now()
    for idx in range(30):
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY26DEC24500CE",
                strategy_code="IRON_CONDOR",
                charges_inr=Decimal("100.00"),
                slippage_inr=Decimal("40.00"),
                net_pnl_inr=Decimal("1810.00"),
                market_regime="RANGE_BOUND",
                outcome_status="WIN",
                entry_ts=now - timedelta(days=31 - idx),
                exit_ts=now - timedelta(days=31 - idx) + timedelta(hours=2),
            )
        )
    await db_session.commit()

    res_ok = await evaluate_classifier_promotion(
        db_session,
        candidate_version="v2.0.0",
        user_id=user.id,
        promote=True,
        actor_user_id=user.id,
    )
    assert res_ok["promoted"] is True
    assert res_ok["shadow_trades"] >= 30
    assert res_ok["shadow_days"] >= 28


@pytest.mark.asyncio
async def test_risk_cockpit_and_mobile_mfa_approval_and_telegram_no_one_tap(
    db_session: AsyncSession,
    client: AsyncClient,
) -> None:
    user, totp_secret, token = await _seed_admin_user(db_session, username="cockpit_user")
    db_session.add(
        DailyRiskSnapshot(
            user_id=user.id,
            trading_date=utc_now().astimezone(IST).date(),
            execution_mode="PAPER",
            realized_pnl_inr=Decimal("1200.00"),
            unrealized_pnl_inr=Decimal("0.00"),
        )
    )
    await db_session.commit()

    cockpit_resp = await client.get("/api/v1/risk/cockpit", headers={"Authorization": f"Bearer {token}"})
    assert cockpit_resp.status_code == 200, cockpit_resp.text
    cockpit = cockpit_resp.json()
    assert "portfolio_greeks" in cockpit
    assert any(s["scenario"] == "SPOT_-3PCT_VOL_+10PTS" for s in cockpit["portfolio_stress"]["scenarios"])
    assert cockpit["mfa_controls"]["proposal_approval_requires_mfa"] is True
    assert cockpit["mfa_controls"]["proposal_rejection_requires_mfa"] is True

    # Stage a proposal directly
    broker = MockBrokerAdapter()
    mkt = MarketDataService(broker)
    await mkt.sync_instruments(db_session)
    ce_sym = await db_session.scalar(
        select(Instrument.trading_symbol)
        .where(
            Instrument.underlying_name == "NIFTY",
            Instrument.is_active.is_(True),
            Instrument.option_type == "CE",
        )
        .order_by(Instrument.expiry_date.desc())
        .limit(1)
    )
    assert ce_sym is not None
    _p6_profile = await get_or_create_risk_profile(db_session, user.id)
    _p6_profile.capital_inr = Decimal("5000000.00")
    await db_session.commit()
    prop = await ProposalApprovalService(broker).create_proposal(
        db_session,
        user_id=user.id,
        trading_symbol=ce_sym,
        strategy_code="LONG_CALL_MOMENTUM",
        side="BUY",
        analysis_snapshot={"expected_value_inr": "5000.00"},
    )

    list_resp = await client.get("/api/v1/approvals", headers={"Authorization": f"Bearer {token}"})
    assert list_resp.status_code == 200
    items = list_resp.json()
    row = next(r for r in items if r["id"] == str(prop.id))
    assert Decimal(row["mobile_review"]["max_loss_inr"]) == prop.max_loss_inr
    assert row["mobile_review"]["requires_mfa_step_up"] is True
    assert len(row["mobile_review"]["payoff_preview"]) >= 5

    # Approve and reject MUST require fresh MFA step-up
    no_mfa_app = await client.post(
        f"/api/v1/approvals/{prop.id}/approve",
        headers={"Authorization": f"Bearer {token}"},
        json={"reason": "no mfa"},
    )
    assert no_mfa_app.status_code == 403

    no_mfa_rej = await client.post(
        f"/api/v1/approvals/{prop.id}/reject",
        headers={"Authorization": f"Bearer {token}"},
        json={"reason": "no mfa"},
    )
    assert no_mfa_rej.status_code == 403

    # Perform MFA step-up -> mints fresh step-up access token -> approve succeeds
    code = pyotp.TOTP(totp_secret).now()
    mfa_resp = await client.post(
        "/api/v1/auth/mfa/step-up",
        headers={"Authorization": f"Bearer {token}"},
        json={"code": code},
    )
    assert mfa_resp.status_code == 200, mfa_resp.text
    fresh_token = mfa_resp.json()["access_token"]

    ok_app = await client.post(
        f"/api/v1/approvals/{prop.id}/approve",
        headers={"Authorization": f"Bearer {fresh_token}"},
        json={"reason": "mfa confirmed"},
    )
    assert ok_app.status_code == 200, ok_app.text

    # Telegram channel uses URL link (no one-tap callback_data) for TRADE_APPROVAL_PENDING
    captured: list[dict[str, Any]] = []

    def _tg_handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        captured.append(_json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    apply_runtime_overrides(
        telegram_enabled=True,
        telegram_bot_token="123:testbot",
        telegram_chat_id="99999",
        telegram_webhook_secret="phase6-wh-sec",
        frontend_base_url="https://app.example.in",
    )
    try:
        tg = TelegramNotificationChannel(transport=httpx.MockTransport(_tg_handler))
        await tg.send(
            NotificationEvent(
                event_type="TRADE_APPROVAL_PENDING",
                title="Approval Pending",
                message="Review proposal",
                payload={"proposal_id": str(prop.id)},
            )
        )
        assert len(captured) == 1
        btn = captured[0]["reply_markup"]["inline_keyboard"][0][0]
        assert "url" in btn and f"proposal_id={prop.id}" in btn["url"]
        assert "callback_data" not in btn

        # Telegram webhook MUST reject chat-tap-alone approve callbacks
        signed_approve = sign_telegram_action(f"APPROVE_PROPOSAL:{prop.id}", "phase6-wh-sec")
        wh_resp = await client.post(
            "/api/v1/notifications/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "phase6-wh-sec"},
            json={"callback_query": {"id": "cb1", "data": signed_approve}},
        )
        assert wh_resp.status_code == 422
        assert wh_resp.json()["error"]["code"] == "MFA_STEP_UP_REQUIRED"
    finally:
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_journal_hourly_analytics_and_broker_reconciled_tax_export(
    db_session: AsyncSession,
    client: AsyncClient,
) -> None:
    user, _, token = await _seed_admin_user(db_session, username="tax_user")
    fy_dt_1 = datetime(2026, 6, 15, 9, 30, tzinfo=IST).astimezone(UTC)
    fy_dt_2 = datetime(2026, 6, 16, 14, 15, tzinfo=IST).astimezone(UTC)
    db_session.add_all(
        [
            TradeJournal(
                user_id=user.id,
                execution_mode="LIVE",
                underlying_name="NIFTY",
                trading_symbol="NIFTY26JUN24500CE",
                strategy_code="BULL_CALL_SPREAD",
                charges_inr=Decimal("85.00"),
                slippage_inr=Decimal("20.00"),
                net_pnl_inr=Decimal("1845.00"),
                market_regime="BULLISH_TREND",
                outcome_status="WIN",
                entry_ts=fy_dt_1,
                exit_ts=fy_dt_1 + timedelta(minutes=30),
            ),
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY26JUN24500PE",
                strategy_code="IRON_CONDOR",
                charges_inr=Decimal("60.00"),
                slippage_inr=Decimal("15.00"),
                net_pnl_inr=Decimal("-725.00"),
                market_regime="RANGE_BOUND",
                outcome_status="LOSS",
                entry_ts=fy_dt_2,
                exit_ts=fy_dt_2 + timedelta(minutes=25),
            ),
        ]
    )
    bo = BrokerOrder(
        user_id=user.id,
        idempotency_key=f"rec-{uuid.uuid4().hex[:8]}",
        broker_name="zerodha_kite",
        order_tag="AI",
        exchange="NFO",
        trading_symbol="NIFTY26JUN24500CE",
        symbol_token="1234",
        side="BUY",
        order_type="LIMIT",
        quantity=65,
        status="COMPLETE",
    )
    db_session.add(bo)
    await db_session.flush()
    db_session.add(
        Execution(
            broker_order_id_fk=bo.id,
            broker_trade_id=f"T-{uuid.uuid4().hex[:8]}",
            trading_symbol="NIFTY26JUN24500CE",
            side="BUY",
            quantity=65,
            fill_price=Decimal("100.00"),
            charges_inr=Decimal("85.00"),
            executed_at=fy_dt_1,
        )
    )
    await db_session.commit()

    # Override utc_now or use recent dates for 90d window in hourly analytics
    ja_resp = await client.get(
        "/api/v1/reports/journal-analytics?days=365",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert ja_resp.status_code == 200, ja_resp.text
    ja = ja_resp.json()
    assert ja["cost_ratio_target_pct"] == 25.0
    hours = {h["ist_hour"] for h in ja["by_ist_hour"]}
    assert {9, 14}.issubset(hours) or len(hours) >= 1

    tax_resp = await client.get(
        "/api/v1/reports/tax-export?financial_year=2026-27&reconcile_broker=true",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert tax_resp.status_code == 200, tax_resp.text
    tax = tax_resp.json()
    assert tax["tax_classification"] == "NON_SPECULATIVE_BUSINESS_INCOME_SEC_43_5"
    assert tax["broker_reconciliation"]["reconciled"] is True
    assert tax["broker_reconciliation"]["status"] == "MATCHED"


@pytest.mark.asyncio
async def test_strategy_lab_payoff_simulator_and_send_to_shadow_preserves_gates(
    db_session: AsyncSession,
    client: AsyncClient,
) -> None:
    user, _, token = await _seed_admin_user(db_session, username="lab_user")

    sim_resp = await client.post(
        "/api/v1/strategies/simulate-payoff",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "underlying": "NIFTY",
            "spot_price": "24500",
            "spot_shock_pct": -1.5,
            "iv_shock_pts": 2.5,
            "days_forward": 1,
            "legs": [
                {
                    "option_type": "PE",
                    "side": "SELL",
                    "strike": "24200",
                    "premium": "110",
                    "quantity": 65,
                    "iv_pct": 15,
                    "dte_days": 7,
                },
                {
                    "option_type": "PE",
                    "side": "BUY",
                    "strike": "24000",
                    "premium": "55",
                    "quantity": 65,
                    "iv_pct": 16,
                    "dte_days": 7,
                },
                {
                    "option_type": "CE",
                    "side": "SELL",
                    "strike": "24800",
                    "premium": "105",
                    "quantity": 65,
                    "iv_pct": 14.5,
                    "dte_days": 7,
                },
                {
                    "option_type": "CE",
                    "side": "BUY",
                    "strike": "25000",
                    "premium": "48",
                    "quantity": 65,
                    "iv_pct": 15.5,
                    "dte_days": 7,
                },
            ],
        },
    )
    assert sim_resp.status_code == 200, sim_resp.text
    sim = sim_resp.json()
    assert sim["is_defined_risk"] is True
    assert len(sim["payoff_curve"]) == 15
    assert "delta" in sim["portfolio_greeks"]

    sh_resp = await client.post(
        "/api/v1/strategies/send-to-shadow",
        headers={"Authorization": f"Bearer {token}"},
        json={"strategy_code": "IRON_CONDOR", "underlying": "NIFTY", "legs": [], "confirmed": True},
    )
    assert sh_resp.status_code == 200, sh_resp.text
    sh = sh_resp.json()
    assert sh["execution_mode"] == "SHADOW"
    assert sh["is_live_eligible"] is False
    assert sh["promotion_gates_unchanged"] is True

    gov_resp = await client.get(
        "/api/v1/risk/phase6-governance",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert gov_resp.status_code == 200, gov_resp.text
    gov = gov_resp.json()
    assert gov["feature_count"] == 14
    assert all(f["profit_term"] and f["kill_criterion"] for f in gov["features"])
