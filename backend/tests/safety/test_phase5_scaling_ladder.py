"""Phase 5 regression & API integration tests: Scaling Ladder, Auto-Demotion & Safety-Review Lock."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pyotp
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerPositionItem
from app.compliance.service import REQUIRED_COMPLIANCE_CHECKS, attest_compliance_check
from app.core.config import TradingMode, apply_runtime_overrides, clear_runtime_overrides, get_settings
from app.core.exceptions import SafetyViolationError
from app.core.security import CryptoVault, JWTManager, hash_password
from app.core.time_utils import utc_now
from app.execution.approval_service import ProposalApprovalService
from app.execution.reconciler import reconcile_broker_positions
from app.models.market import Instrument
from app.models.risk import RiskEvent, RiskProfile
from app.models.strategy import StrategyVersion
from app.models.trading import TradeJournal
from app.models.user import EncryptedBrokerCredential, User
from app.strategies.registry import sync_strategy_catalog
from app.strategies.scaling_ladder import (
    STAGE_LIVE_MICRO,
    STAGE_LIVE_SCALE,
    STAGE_LIVE_SMALL,
    STAGE_PAPER_SHADOW,
    advance_strategy_scaling_stage,
    evaluate_and_apply_auto_demotion,
    evaluate_strategy_scaling_ladder,
    resolve_live_ladder_lot_cap,
)


async def _create_ladder_user(
    db: AsyncSession,
    *,
    username: str,
    capital_inr: Decimal = Decimal("500000.00"),
) -> User:
    user = User(
        email=f"{username}@aioptions.in",
        username=username,
        full_name=username,
        password_hash=hash_password("StrongPass#2026"),
        role="ADMIN",
        is_active=True,
    )
    db.add(user)
    await db.flush()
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
            evidence_note="phase5-test",
        )
    await db.commit()
    return user


async def _seed_journal_trades(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    strategy_code: str,
    execution_mode: str,
    pnls: list[Decimal],
    start_ts: datetime,
    step: timedelta,
) -> None:
    for i, pnl in enumerate(pnls):
        entry_t = start_ts + (step * i)
        exit_t = entry_t + timedelta(minutes=20)
        outcome = "WIN" if pnl > Decimal("0") else ("LOSS" if pnl < Decimal("0") else "BREAKEVEN")
        db.add(
            TradeJournal(
                user_id=user_id,
                execution_mode=execution_mode,
                underlying_name="NIFTY",
                trading_symbol="NIFTY22DEC2625000CE",
                strategy_code=strategy_code,
                market_regime="BULLISH_TREND",
                outcome_status=outcome,
                net_pnl_inr=pnl,
                charges_inr=Decimal("50.00"),
                slippage_inr=Decimal("15.00"),
                entry_ts=entry_t,
                exit_ts=exit_t,
            )
        )
    await db.commit()


async def test_paper_to_live_micro_gate_enforces_weeks_trades_expectancy_and_drawdown(
    db_session: AsyncSession,
) -> None:
    """Paper -> Live Micro 1 lot strictly requires >=6w (42d), >=50 trades, net expectancy > 0, and max DD < 8%."""
    user = await _create_ladder_user(db_session, username="p5_paper_gate", capital_inr=Decimal("100000.00"))
    await sync_strategy_catalog(db_session)
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)

    # 1. Fresh strategy with 0 trades -> blocked
    with pytest.raises(SafetyViolationError, match="PAPER_TRADES_UNDER_50"):
        await advance_strategy_scaling_stage(
            db_session, strategy_code="LONG_CALL_MOMENTUM", user_id=user.id, actor_user_id=user.id
        )

    # 2. Seed 50 PAPER trades spanning 45 days BUT negative expectancy -> blocked
    await _seed_journal_trades(
        db_session,
        user_id=user.id,
        strategy_code="LONG_CALL_MOMENTUM",
        execution_mode="PAPER",
        pnls=[Decimal("-120.00")] * 50,
        start_ts=now - timedelta(days=46),
        step=timedelta(hours=21),
    )
    with pytest.raises(SafetyViolationError, match="NON_POSITIVE_PAPER_EXPECTANCY"):
        await advance_strategy_scaling_stage(
            db_session, strategy_code="LONG_CALL_MOMENTUM", user_id=user.id, actor_user_id=user.id
        )

    # 3. Use BULL_PUT_SPREAD with >=50 trades / 45d & positive net expectancy, EXCEPT peak DD = 10% (>= 8%)
    dd_pnls = [Decimal("-1000.00")] * 10 + [Decimal("500.00")] * 40  # DD = -10k / 100k = 10% >= 8%, net = +10k
    await _seed_journal_trades(
        db_session,
        user_id=user.id,
        strategy_code="BULL_PUT_SPREAD",
        execution_mode="PAPER",
        pnls=dd_pnls,
        start_ts=now - timedelta(days=46),
        step=timedelta(hours=21),
    )
    dd_state = await evaluate_strategy_scaling_ladder(
        db_session, strategy_code="BULL_PUT_SPREAD", user_id=user.id
    )
    assert dd_state["eligible_for_next_stage"] is False
    assert "PAPER_MAX_DRAWDOWN_GE_8PCT" in dd_state["blockers"]
    assert dd_state["paper_summary"]["max_drawdown_pct"] >= 8.0

    # 4. Seed IRON_CONDOR with 50 trades spanning 45 days, net expectancy +400/trade & DD < 2% -> PASSES to 1 lot
    ok_pnls = [Decimal("600.00") if i % 4 != 0 else Decimal("-200.00") for i in range(52)]
    await _seed_journal_trades(
        db_session,
        user_id=user.id,
        strategy_code="IRON_CONDOR",
        execution_mode="PAPER",
        pnls=ok_pnls,
        start_ts=now - timedelta(days=46),
        step=timedelta(hours=21),
    )
    # Trying to jump straight to 2 lots from Paper is blocked
    with pytest.raises(SafetyViolationError, match="PAPER_MUST_ADVANCE_TO_1_LOT_MICRO_FIRST"):
        await advance_strategy_scaling_stage(
            db_session,
            strategy_code="IRON_CONDOR",
            user_id=user.id,
            actor_user_id=user.id,
            target_lots=2,
        )

    res = await advance_strategy_scaling_stage(
        db_session, strategy_code="IRON_CONDOR", user_id=user.id, actor_user_id=user.id
    )
    assert res["current_stage"] == STAGE_LIVE_MICRO
    assert res["allowed_max_lots"] == 1
    assert res["live_eligible"] is True


async def test_live_micro_1_lot_cap_and_30_trade_expectancy_divergence_gate(
    db_session: AsyncSession,
) -> None:
    """Enforced ladder blocks PAPER_SHADOW live orders, caps LIVE_MICRO to 1 lot, and checks <=30% divergence."""
    user = await _create_ladder_user(db_session, username="p5_micro_cap", capital_inr=Decimal("5000000.00"))
    broker = MockBrokerAdapter(initial_cash_inr=Decimal("5000000.00"))

    async def _confirmed_margin(legs):
        m = await MockBrokerAdapter.get_margin(broker, legs)
        m.is_estimated = False
        return m

    broker.get_margin = _confirmed_margin  # type: ignore[method-assign]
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

    now = utc_now()
    # Seed qualifying paper baseline for LONG_CALL_MOMENTUM (avg +500/trade over 45 days)
    await _seed_journal_trades(
        db_session,
        user_id=user.id,
        strategy_code="LONG_CALL_MOMENTUM",
        execution_mode="PAPER",
        pnls=[Decimal("4000.00")] * 52,
        start_ts=now - timedelta(days=46),
        step=timedelta(hours=20),
    )

    try:
        apply_runtime_overrides(
            trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
            live_execution_enabled=True,
            broker_adapter="angel_one",
            angel_static_ip="203.0.113.10",
            ladder_enforce_live_gate=True,
            # Isolate the ladder gate: the strategy promotion gate now also
            # defaults ON and would otherwise block first with its own error.
            strategy_enforce_promotion_gate=False,
        )
        # 1. Still PAPER_SHADOW -> LIVE proposal creation blocked when ladder_enforce_live_gate=True
        with pytest.raises(SafetyViolationError, match="SCALING_LADDER_LIVE_BLOCKED|PAPER_SHADOW"):
            await svc.create_proposal(
                db_session,
                user_id=user.id,
                trading_symbol=inst.trading_symbol,
                strategy_code="LONG_CALL_MOMENTUM",
                side="BUY",
            )

        # 2. Advance to LIVE_MICRO_1_LOT -> creates proposal strictly capped at 1 lot even on ₹50L capital!
        await advance_strategy_scaling_stage(
            db_session, strategy_code="LONG_CALL_MOMENTUM", user_id=user.id, actor_user_id=user.id
        )
        prop = await svc.create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=inst.trading_symbol,
            strategy_code="LONG_CALL_MOMENTUM",
            side="BUY",
        )
        assert prop.quantity == inst.lot_size  # Strictly capped at 1 lot!

        # 3. Seed 29 live trades -> blocked from LIVE_SMALL_2_3_LOTS (< 30 live trades)
        # Note: use a fresh micro start timestamp 2 days ago so all live trades qualify
        ver = await db_session.scalar(
            select(StrategyVersion).where(StrategyVersion.scaling_stage == STAGE_LIVE_MICRO)
        )
        assert ver is not None
        ver.stage_entered_at = now - timedelta(days=15)
        await db_session.commit()

        await _seed_journal_trades(
            db_session,
            user_id=user.id,
            strategy_code="LONG_CALL_MOMENTUM",
            execution_mode="LIVE",
            pnls=[Decimal("3600.00")] * 29,
            start_ts=now - timedelta(days=14),
            step=timedelta(hours=8),
        )
        with pytest.raises(SafetyViolationError, match="MICRO_LIVE_TRADES_UNDER_30"):
            await advance_strategy_scaling_stage(
                db_session, strategy_code="LONG_CALL_MOMENTUM", user_id=user.id, actor_user_id=user.id
            )

        # 4. Seed BEAR_CALL_SPREAD with divergent live expectancy (avg +100 vs paper +500 -> 80% div > 30%)
        await _seed_journal_trades(
            db_session,
            user_id=user.id,
            strategy_code="BEAR_CALL_SPREAD",
            execution_mode="PAPER",
            pnls=[Decimal("500.00")] * 50,
            start_ts=now - timedelta(days=46),
            step=timedelta(hours=22),
        )
        await advance_strategy_scaling_stage(
            db_session, strategy_code="BEAR_CALL_SPREAD", user_id=user.id, actor_user_id=user.id
        )
        bcs_ver = await db_session.scalar(
            select(StrategyVersion)
            .where(StrategyVersion.scaling_stage == STAGE_LIVE_MICRO)
            .order_by(StrategyVersion.stage_entered_at.desc())
        )
        assert bcs_ver is not None
        await _seed_journal_trades(
            db_session,
            user_id=user.id,
            strategy_code="BEAR_CALL_SPREAD",
            execution_mode="LIVE",
            pnls=[Decimal("100.00")] * 31,
            start_ts=utc_now() + timedelta(minutes=1),
            step=timedelta(minutes=25),
        )
        with pytest.raises(SafetyViolationError, match="LIVE_EXPECTANCY_DIVERGENCE_GT_30PCT"):
            await advance_strategy_scaling_stage(
                db_session, strategy_code="BEAR_CALL_SPREAD", user_id=user.id, actor_user_id=user.id
            )

        # 5. Add the 30th trade within 30% of paper (3600 avg vs 4000 = 10% div) -> advances to LIVE_SMALL_2_3_LOTS
        await _seed_journal_trades(
            db_session,
            user_id=user.id,
            strategy_code="LONG_CALL_MOMENTUM",
            execution_mode="LIVE",
            pnls=[Decimal("3600.00")],
            start_ts=now - timedelta(hours=1),
            step=timedelta(minutes=30),
        )
        with pytest.raises(SafetyViolationError, match="LIVE_SMALL_STAGE_REQUIRES_2_TO_3_LOTS"):
            await advance_strategy_scaling_stage(
                db_session,
                strategy_code="LONG_CALL_MOMENTUM",
                user_id=user.id,
                actor_user_id=user.id,
                target_lots=4,
            )
        adv = await advance_strategy_scaling_stage(
            db_session,
            strategy_code="LONG_CALL_MOMENTUM",
            user_id=user.id,
            actor_user_id=user.id,
            target_lots=3,
        )
        assert adv["current_stage"] == STAGE_LIVE_SMALL
        assert adv["allowed_max_lots"] == 3
    finally:
        clear_runtime_overrides()


async def test_equity_growth_1l_and_50_positive_trades_per_scale_step(
    db_session: AsyncSession,
) -> None:
    """Each +1 lot step from Live Small/Scale requires >=50 positive-expectancy trades AND +₹1,00,000 equity growth."""
    user = await _create_ladder_user(db_session, username="p5_scale_eq", capital_inr=Decimal("500000.00"))
    await sync_strategy_catalog(db_session)
    versions = await sync_strategy_catalog(db_session)
    ver = versions["BULL_CALL_SPREAD"]

    # Place BULL_CALL_SPREAD directly in LIVE_SMALL_2_3_LOTS at 3 lots, baseline equity 5,00,000
    t0 = utc_now() - timedelta(days=30)
    ver.scaling_stage = STAGE_LIVE_SMALL
    ver.allowed_max_lots = 3
    ver.lifecycle_mode = "LIVE_ELIGIBLE"
    ver.live_eligible = True
    ver.promoted_at = t0
    ver.stage_entered_at = t0
    ver.stage_baseline_equity_inr = Decimal("500000.00")
    await db_session.commit()

    # Seed 49 positive live trades -> blocked even with +₹1.5L equity growth (< 50 trades!)
    await _seed_journal_trades(
        db_session,
        user_id=user.id,
        strategy_code="BULL_CALL_SPREAD",
        execution_mode="LIVE",
        pnls=[Decimal("2200.00")] * 49,
        start_ts=t0 + timedelta(hours=1),
        step=timedelta(hours=10),
    )
    with pytest.raises(SafetyViolationError, match="STAGE_TRADES_UNDER_50"):
        await advance_strategy_scaling_stage(
            db_session,
            strategy_code="BULL_CALL_SPREAD",
            user_id=user.id,
            actor_user_id=user.id,
            current_equity_inr=Decimal("650000.00"),
        )

    # Add 50th positive live trade, test insufficient equity (< +₹1L) -> blocked
    await _seed_journal_trades(
        db_session,
        user_id=user.id,
        strategy_code="BULL_CALL_SPREAD",
        execution_mode="LIVE",
        pnls=[Decimal("2200.00")],
        start_ts=utc_now() - timedelta(minutes=45),
        step=timedelta(minutes=20),
    )
    with pytest.raises(SafetyViolationError, match="EQUITY_GROWTH_UNDER_100000_INR"):
        await advance_strategy_scaling_stage(
            db_session,
            strategy_code="BULL_CALL_SPREAD",
            user_id=user.id,
            actor_user_id=user.id,
            current_equity_inr=Decimal("580000.00"),
        )

    # Trying to jump +2 lots (3 -> 5) even with ₹7,50,000 equity is blocked (1 step per 50 trades)
    with pytest.raises(SafetyViolationError, match="ONE_STEP_SCALE_ONLY_REQUIRES_50_TRADES_PER_SIZE"):
        await advance_strategy_scaling_stage(
            db_session,
            strategy_code="BULL_CALL_SPREAD",
            user_id=user.id,
            actor_user_id=user.id,
            current_equity_inr=Decimal("750000.00"),
            target_lots=5,
        )

    # Valid +1 step (3 -> 4 lots) with >=50 trades and +₹1,00,000 equity growth -> advances to LIVE_SCALE!
    scaled = await advance_strategy_scaling_stage(
        db_session,
        strategy_code="BULL_CALL_SPREAD",
        user_id=user.id,
        actor_user_id=user.id,
        current_equity_inr=Decimal("605000.00"),
    )
    assert scaled["current_stage"] == STAGE_LIVE_SCALE
    assert scaled["allowed_max_lots"] == 4
    assert Decimal(scaled["stage_baseline_equity_inr"]) == Decimal("605000.00")


async def test_30_trade_negative_expectancy_auto_demotion_to_shadow(
    db_session: AsyncSession,
) -> None:
    """Trailing 30 live trades with net expectancy < 0 auto-demotes strategy back to PAPER_SHADOW & blocks live."""
    user = await _create_ladder_user(db_session, username="p5_demote", capital_inr=Decimal("500000.00"))
    versions = await sync_strategy_catalog(db_session)
    ver = versions["ORB_GAMMA_SCALP"]
    t0 = utc_now() - timedelta(days=20)
    ver.scaling_stage = STAGE_LIVE_SMALL
    ver.allowed_max_lots = 2
    ver.lifecycle_mode = "LIVE_ELIGIBLE"
    ver.live_eligible = True
    ver.promoted_at = t0
    ver.stage_entered_at = t0
    ver.stage_baseline_equity_inr = Decimal("500000.00")
    await db_session.commit()

    # Record 30 losing live trades
    await _seed_journal_trades(
        db_session,
        user_id=user.id,
        strategy_code="ORB_GAMMA_SCALP",
        execution_mode="LIVE",
        pnls=[Decimal("-350.00")] * 30,
        start_ts=t0 + timedelta(hours=1),
        step=timedelta(hours=12),
    )

    dem = await evaluate_and_apply_auto_demotion(
        db_session, strategy_code="ORB_GAMMA_SCALP", user_id=user.id, commit=True
    )
    assert dem["demoted_now"] is True
    assert dem["is_demoted"] is True
    assert dem["trailing_live_trades"] == 30
    assert dem["trailing_live_expectancy_inr"] < 0.0

    await db_session.refresh(ver)
    assert ver.scaling_stage == STAGE_PAPER_SHADOW
    assert ver.lifecycle_mode == "SHADOW"
    assert ver.live_eligible is False
    assert ver.allowed_max_lots == 0
    assert ver.demoted_at is not None

    with pytest.raises(SafetyViolationError, match="auto-demoted"):
        await resolve_live_ladder_lot_cap(db_session, strategy_code="ORB_GAMMA_SCALP", user_id=user.id)

    dem_ev = await db_session.scalar(
        select(RiskEvent).where(RiskEvent.user_id == user.id, RiskEvent.event_type == "STRATEGY_AUTO_DEMOTED")
    )
    assert dem_ev is not None


async def test_safety_incident_turns_live_off_and_blocks_until_manual_mfa_review(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Any safety incident immediately forces live execution OFF and locks live until MFA-verified manual review."""
    try:
        clear_runtime_overrides()
        # 1. Bootstrap admin + enroll MFA
        await client.post(
            "/api/v1/auth/bootstrap",
            json={
                "email": "p5safe@aioptions.in",
                "username": "p5safe_admin",
                "full_name": "P5 Safe Admin",
                "password": "StrongPass#2026",
            },
        )
        login = await client.post(
            "/api/v1/auth/login",
            json={"identifier": "p5safe_admin", "password": "StrongPass#2026"},
        )
        tok = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {tok}"}

        mfa_setup = await client.post("/api/v1/auth/mfa/setup", headers=headers, json={})
        secret = mfa_setup.json()["secret"]
        mfa_ver = await client.post(
            "/api/v1/auth/mfa/verify",
            headers=headers,
            json={"code": pyotp.TOTP(secret).now()},
        )
        mfa_headers = {"Authorization": f"Bearer {mfa_ver.json()['access_token']}"}

        user = await db_session.scalar(select(User).where(User.username == "p5safe_admin"))
        assert user is not None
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
                db_session, user_id=user.id, check_code=code, is_satisfied=True, evidence_note="p5-live"
            )
        await db_session.commit()

        # Enable live mode temporarily
        apply_runtime_overrides(
            trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
            live_execution_enabled=True,
            broker_adapter="angel_one",
            angel_api_key="key",
            angel_client_id="C123",
            angel_static_ip="203.0.113.10",
        )
        assert get_settings().live_execution_enabled is True

        # 2. Trigger real broker position drift safety incident
        drift_broker = MockBrokerAdapter()
        drift_broker._positions["NFO:50099:INTRADAY"] = BrokerPositionItem(
            exchange="NFO",
            trading_symbol="NIFTY22DEC2624600CE",
            symbol_token="50099",
            product_type="INTRADAY",
            net_quantity=65,
            buy_avg_price=Decimal("100.00"),
            sell_avg_price=Decimal("0.00"),
            ltp=Decimal("105.00"),
            realized_pnl_inr=Decimal("0.00"),
            unrealized_pnl_inr=Decimal("325.00"),
        )
        await reconcile_broker_positions(db_session, broker=drift_broker, user_id=user.id)

        # Live MUST immediately be OFF in runtime settings & RiskProfile locked
        assert get_settings().live_execution_enabled is False
        assert get_settings().trading_mode == TradingMode.PAPER
        status_res = (await client.get("/api/v1/risk/status", headers=mfa_headers)).json()
        assert status_res["live_safety_review_required"] is True
        assert "POSITION_DRIFT" in (status_res["live_safety_incident_reason"] or "")

        # Attempting to re-enable LIVE mode is blocked until manual review
        mode_block = await client.post(
            "/api/v1/system/mode",
            headers=mfa_headers,
            json={
                "trading_mode": "LIVE_APPROVAL_REQUIRED",
                "broker_adapter": "angel_one",
                "live_execution_enabled": True,
                "confirmed": True,
                "reason": "Retry live after drift",
            },
        )
        assert mode_block.status_code in {400, 403, 422}

        # Live proposal creation also blocked by safety lock
        with pytest.raises(SafetyViolationError, match="manual safety review"):
            await resolve_live_ladder_lot_cap(db_session, strategy_code="LONG_CALL_MOMENTUM", user_id=user.id)

        # Clear with stale (>5m) MFA -> 403; clear with unconfirmed -> 400/422; fresh MFA + confirmed -> succeeds
        from app.models.user import UserSession

        sess = await db_session.scalar(select(UserSession).where(UserSession.user_id == user.id))
        assert sess is not None
        stale_ts = utc_now() - timedelta(minutes=10)
        sess.mfa_verified_at = stale_ts
        await db_session.commit()
        stale_tok, _ = JWTManager(get_settings()).create_access_token(
            user_id=str(user.id),
            role=user.role,
            session_id=str(sess.id),
            mfa_verified=True,
            mfa_verified_at=stale_ts,
        )
        stale_clear = await client.post(
            "/api/v1/risk/safety-review/clear",
            headers={"Authorization": f"Bearer {stale_tok}"},
            json={"resolution_notes": "Audited broker netbook", "confirmed": True},
        )
        assert stale_clear.status_code == 403

        step_up = await client.post(
            "/api/v1/auth/mfa/step-up",
            headers=mfa_headers,
            json={"code": pyotp.TOTP(secret).now()},
        )
        fresh_headers = {"Authorization": f"Bearer {step_up.json()['access_token']}"}
        unconfirmed_clear = await client.post(
            "/api/v1/risk/safety-review/clear",
            headers=fresh_headers,
            json={"resolution_notes": "Audited broker netbook", "confirmed": False},
        )
        assert unconfirmed_clear.status_code in {400, 422}

        clear_ok = await client.post(
            "/api/v1/risk/safety-review/clear",
            headers=fresh_headers,
            json={"resolution_notes": "Reconciled untracked broker fill", "confirmed": True},
        )
        assert clear_ok.status_code == 200
        clear_data = clear_ok.json()
        assert clear_data["live_safety_review_required"] is False
        assert clear_data["live_execution_enabled"] is False  # Stays OFF until explicit operator toggle
    finally:
        clear_runtime_overrides()


async def test_scaling_ladder_api_endpoints_progress_and_blocked_scale_up(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """API endpoints expose stage/gate progress and block scale-up attempts that violate gates."""
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "p5api@aioptions.in",
            "username": "p5api_admin",
            "full_name": "P5 API Admin",
            "password": "StrongPass#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "p5api_admin", "password": "StrongPass#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # 1. Initial ladder fetch -> PAPER_SHADOW with unmet gate blockers
    list_res = await client.get("/api/v1/strategies/scaling-ladder", headers=headers)
    assert list_res.status_code == 200
    rows = list_res.json()
    lcm = next(r for r in rows if r["strategy_code"] == "LONG_CALL_MOMENTUM")
    assert lcm["current_stage"] == STAGE_PAPER_SHADOW
    assert lcm["allowed_max_lots"] == 0
    assert lcm["eligible_for_next_stage"] is False
    assert "PAPER_TRADES_UNDER_50" in lcm["blockers"]

    # 2. Attempting scale-up via API fails closed cleanly
    blocked_res = await client.post(
        "/api/v1/strategies/LONG_CALL_MOMENTUM/scale-up",
        headers=headers,
        json={"target_lots": 1, "confirmed": True},
    )
    assert blocked_res.status_code in {400, 422}

    # 3. Seed qualifying 6-week / 50-trade history -> API permits 1-lot advancement
    user = await db_session.scalar(select(User).where(User.username == "p5api_admin"))
    assert user is not None
    await _seed_journal_trades(
        db_session,
        user_id=user.id,
        strategy_code="LONG_CALL_MOMENTUM",
        execution_mode="PAPER",
        pnls=[Decimal("400.00")] * 52,
        start_ts=utc_now() - timedelta(days=45),
        step=timedelta(hours=20),
    )

    detail_res = await client.get("/api/v1/strategies/LONG_CALL_MOMENTUM/ladder", headers=headers)
    assert detail_res.status_code == 200
    assert detail_res.json()["eligible_for_next_stage"] is True

    promote_res = await client.post(
        "/api/v1/strategies/LONG_CALL_MOMENTUM/scale-up",
        headers=headers,
        json={"target_lots": 1, "confirmed": True},
    )
    assert promote_res.status_code == 200
    assert promote_res.json()["current_stage"] == STAGE_LIVE_MICRO
    assert promote_res.json()["allowed_max_lots"] == 1
