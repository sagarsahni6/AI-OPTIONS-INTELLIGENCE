"""Track-1 audit fixes (Group B): H-16/H-17/H-18, M-02/M-05/M-06/M-08, L-01/L-08."""

from __future__ import annotations

import inspect
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.backtesting.charges import calculate_option_trade_charges
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.core.exceptions import ConflictError, SafetyViolationError
from app.core.security import hash_password
from app.core.time_utils import utc_now
from app.execution.approval_service import ProposalApprovalService
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument
from app.models.risk import RiskProfile
from app.models.shadow import ShadowCandidate
from app.models.user import User
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.profit_gates import (
    SCALP_SHADOW_GATE_CODE,
    apply_due_risk_limit_updates,
    assert_scalp_shadow_gate,
    detect_loosened_risk_limits,
    ledger_expectancy_from_rows,
)
from app.risk.sizing import calculate_long_option_size


async def _seed_user(db, *, capital: str = "2000000.00", tier: str = "STANDARD"):
    user = User(
        email=f"b-{uuid.uuid4().hex[:6]}@aioptions.in",
        username=f"b_{uuid.uuid4().hex[:6]}",
        full_name="B Test",
        password_hash=hash_password("StrongPass#2026"),
        role="ADMIN",
    )
    db.add(user)
    await db.flush()
    profile = RiskProfile(
        user_id=user.id,
        capital_inr=Decimal(capital),
        profile_tier=tier,
        risk_per_trade_pct=Decimal("1.00"),
        max_risk_per_trade_pct=Decimal("1.50"),
        intraday_risk_pct=Decimal("1.00"),
        daily_loss_limit_pct=Decimal("10.00"),
        weekly_loss_limit_pct=Decimal("20.00"),
        max_simultaneous_positions=4,
    )
    db.add(profile)
    await db.commit()
    return user, profile


async def _nifty_ce_legs(db, broker):
    await MarketDataService(broker).sync_instruments(db)
    all_ce = list(
        (
            await db.scalars(
                select(Instrument).where(
                    Instrument.underlying_name == "NIFTY",
                    Instrument.is_active.is_(True),
                    Instrument.option_type == "CE",
                )
            )
        ).all()
    )
    exp = sorted({o.expiry_date for o in all_ce if o.expiry_date is not None})[0]
    opts = sorted([o for o in all_ce if o.expiry_date == exp], key=lambda x: x.strike_price or Decimal("0"))
    mid = len(opts) // 2
    return opts[mid], opts[mid + 2]


# --- H-18 / L-04 ---------------------------------------------------------------


async def test_client_lot_size_ignored_and_ratio_validated(db_session):
    user, _profile = await _seed_user(db_session)
    broker = MockBrokerAdapter()
    atm, wing = await _nifty_ce_legs(db_session, broker)
    svc = ProposalApprovalService(broker)
    prop = await svc.create_proposal(
        db_session,
        user_id=user.id,
        trading_symbol=wing.trading_symbol,
        strategy_code="BEAR_CALL_SPREAD",
        side="SELL",
        legs_override=[
            {"trading_symbol": atm.trading_symbol, "side": "SELL", "ratio": 1, "lot_size": 1},
            {"trading_symbol": wing.trading_symbol, "side": "BUY", "ratio": 1, "lot_size": 1},
        ],
        analysis_snapshot={"expected_value_inr": "5000.00"},
    )
    # Server lot size wins over the lying client lot_size=1
    assert all(leg["lot_size"] == atm.lot_size for leg in prop.legs_payload)
    assert all(leg["quantity"] % atm.lot_size == 0 for leg in prop.legs_payload)

    with pytest.raises(SafetyViolationError) as exc:
        await svc.create_proposal(
            db_session,
            user_id=user.id,
            trading_symbol=wing.trading_symbol,
            strategy_code="BEAR_CALL_SPREAD",
            side="SELL",
            legs_override=[
                {"trading_symbol": atm.trading_symbol, "side": "SELL", "ratio": 5},
                {"trading_symbol": wing.trading_symbol, "side": "BUY", "ratio": 1},
            ],
            analysis_snapshot={"expected_value_inr": "5000.00"},
        )
    assert exc.value.code == "LEG_RATIO_INVALID"


def test_create_proposal_has_no_client_max_loss_override():
    # M-05: the AI stage endpoint must not pass a max-loss override (C11)
    params = inspect.signature(ProposalApprovalService.create_proposal).parameters
    assert "max_loss_per_lot_override" not in params


# --- M-02 / L-01 -----------------------------------------------------------------


async def test_binding_hash_covers_product_type_and_double_decision_conflicts(db_session):
    user, _profile = await _seed_user(db_session)
    broker = MockBrokerAdapter()
    atm, _wing = await _nifty_ce_legs(db_session, broker)
    svc = ProposalApprovalService(broker)
    prop = await svc.create_proposal(
        db_session,
        user_id=user.id,
        trading_symbol=atm.trading_symbol,
        strategy_code="LONG_CALL_MOMENTUM",
        side="BUY",
        analysis_snapshot={"expected_value_inr": "5000.00"},
    )
    # Tamper with an executor-consumed field that the old hash omitted
    prop.product_type = "DELIVERY"
    await db_session.commit()
    with pytest.raises(SafetyViolationError) as exc:
        await svc.approve_proposal(db_session, user_id=user.id, proposal_id=prop.id)
    assert exc.value.code == "HASH_MISMATCH"

    prop2 = await svc.create_proposal(
        db_session,
        user_id=user.id,
        trading_symbol=atm.trading_symbol,
        strategy_code="LONG_CALL_MOMENTUM",
        side="BUY",
        analysis_snapshot={"expected_value_inr": "5000.00"},
    )
    await svc.approve_proposal(db_session, user_id=user.id, proposal_id=prop2.id)
    with pytest.raises(ConflictError):
        await svc.reject_proposal(db_session, user_id=user.id, proposal_id=prop2.id)


# --- H-16 / H-17 -------------------------------------------------------------------


def _ledger_row(
    *, days_ago: int, net: str = "120.00", quality: str = "80.00", capital: str = "25000.00", strike: int = 24500
):
    ts = utc_now() - timedelta(days=days_ago)
    _entry_px = Decimal("100.00")
    _gross = Decimal(net) + Decimal("60.00")
    _exit_px = _entry_px + _gross / Decimal("65")
    _charges = calculate_option_trade_charges(
        side="BUY", price=_entry_px, quantity=65
    ).total_charges_inr + calculate_option_trade_charges(
        side="SELL", price=_exit_px, quantity=65
    ).total_charges_inr
    _gross = Decimal(net) + _charges
    _exit_px = _entry_px + _gross / Decimal("65")
    return ShadowCandidate(
        candidate_ref=f"t-{uuid.uuid4().hex[:10]}",
        source="PAPER",
        underlying_name="NIFTY",
        strategy_code="VWAP_BREAKOUT_SCALP",
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        decision="VETOED",
        executed=False,
        veto_reasons=[SCALP_SHADOW_GATE_CODE],
        entry_rule_failures=[],
        quality_score=Decimal(quality),
        reward_to_risk=Decimal("1.50"),
        max_loss_per_lot_inr=Decimal("500.00"),
        capital_inr=Decimal(capital),
        suggested_lots=1,
        legs=[
            {
                "trading_symbol": f"NIFTY{strike}CE",
                "side": "BUY",
                "quantity": 65,
                "lot_size": 65,
                "lots": 1,
                "entry_price": str(_entry_px),
            }
        ],
        entry_ts=ts,
        status="SETTLED",
        exit_ts=ts + timedelta(minutes=15),
        net_pnl_inr=Decimal(net),
        gross_pnl_inr=_gross,
        settlement_marks={"lots_settled": 1, f"NIFTY{strike}CE": str(_exit_px)},
    )


def test_ledger_evidence_dedupes_and_filters():
    rows = [_ledger_row(days_ago=1) for _ in range(10)]  # same setup, same day
    stats = ledger_expectancy_from_rows(rows, strategy_code="VWAP_BREAKOUT_SCALP")
    assert stats.sample_count == 1

    low_q = [_ledger_row(days_ago=i + 1, quality="40.00") for i in range(5)]
    assert ledger_expectancy_from_rows(low_q, strategy_code="VWAP_BREAKOUT_SCALP").sample_count == 0

    big_cap = [_ledger_row(days_ago=i + 1, capital="500000.00") for i in range(5)]
    assert ledger_expectancy_from_rows(big_cap, strategy_code="VWAP_BREAKOUT_SCALP").sample_count == 0

    # Hurdle: expectancy 50 < 15% of 500 max loss -> not proven at 30 samples
    weak = [_ledger_row(days_ago=i + 1, net="50.00") for i in range(30)]
    weak_stats = ledger_expectancy_from_rows(weak, strategy_code="VWAP_BREAKOUT_SCALP")
    assert weak_stats.sample_count == 30
    assert weak_stats.shadow_proven is False


async def test_scalp_gate_blocks_small_account_without_proof(db_session):
    user, profile = await _seed_user(db_session, capital="25000.00", tier="SMALL_ACCOUNT")
    with pytest.raises(SafetyViolationError) as exc:
        await assert_scalp_shadow_gate(
            db_session,
            user_id=user.id,
            profile=profile,
            strategy_code="VWAP_BREAKOUT_SCALP",
            dte_days=2,
            equity_inr=Decimal("25000.00"),
        )
    assert exc.value.code == "SCALP_SHADOW_GATE"

    # Large equity + STANDARD tier: gate does not apply
    user2, profile2 = await _seed_user(db_session, capital="500000.00", tier="STANDARD")
    await assert_scalp_shadow_gate(
        db_session,
        user_id=user2.id,
        profile=profile2,
        strategy_code="VWAP_BREAKOUT_SCALP",
        dte_days=2,
        equity_inr=Decimal("500000.00"),
    )

    # Declared capital cannot switch the gate off: equity keys it
    with pytest.raises(SafetyViolationError):
        await assert_scalp_shadow_gate(
            db_session,
            user_id=user2.id,
            profile=profile2,
            strategy_code="VWAP_BREAKOUT_SCALP",
            dte_days=2,
            equity_inr=Decimal("25000.00"),
        )


# --- M-06 ---------------------------------------------------------------------------


async def test_loosening_detection_covers_capital_and_tier(db_session):
    _user, profile = await _seed_user(db_session, capital="50000.00", tier="SMALL_ACCOUNT")
    loosened = detect_loosened_risk_limits(
        profile,
        risk_per_trade_pct=profile.risk_per_trade_pct,
        max_risk_per_trade_pct=profile.max_risk_per_trade_pct,
        scalping_risk_pct=None,
        intraday_risk_pct=None,
        swing_risk_pct=None,
        daily_loss_limit_pct=profile.daily_loss_limit_pct,
        weekly_loss_limit_pct=profile.weekly_loss_limit_pct,
        max_simultaneous_positions=profile.max_simultaneous_positions,
        consecutive_loss_pause_count=profile.consecutive_loss_pause_count,
        max_open_exposure_pct=profile.max_open_exposure_pct,
        max_bid_ask_spread_pct=profile.max_bid_ask_spread_pct,
        allow_naked_short=False,
        allow_averaging_losers=False,
        capital_inr=Decimal("200000.00"),
        profile_tier="STANDARD",
    )
    assert loosened["capital_inr"] == "200000.00"
    assert loosened["profile_tier"] == "STANDARD"

    profile.pending_risk_limits = {"capital_inr": "200000.00", "profile_tier": "STANDARD"}
    profile.pending_limits_effective_date = utc_now().date()
    applied = await apply_due_risk_limit_updates(db_session, profile)
    assert applied is True
    assert profile.capital_inr == Decimal("200000.00")
    assert profile.profile_tier == "STANDARD"


# --- M-08 / L-08 ----------------------------------------------------------------------


def test_long_option_sizing_premium_floor():
    res = calculate_long_option_size(
        capital_inr=Decimal("1000000.00"),
        risk_pct=Decimal("2.00"),
        entry_price=Decimal("100.00"),
        stop_loss_price=Decimal("99.95"),
        lot_size=65,
        estimated_charges_per_lot=Decimal("50.00"),
    )
    # Premium-at-risk floor: 6500 premium + 50 charges; budget 20000 -> 3 lots (not ~375)
    assert res.lots == 3
    res0 = calculate_long_option_size(
        capital_inr=Decimal("1000000.00"),
        risk_pct=Decimal("2.00"),
        entry_price=Decimal("100.00"),
        stop_loss_price=Decimal("99.95"),
        lot_size=65,
        estimated_charges_per_lot=Decimal("50.00"),
        is_0dte=True,
    )
    assert res0.lots == 3  # full premium at risk on 0DTE


def test_r03_rejects_future_dated_quote(db_session):
    _user, profile = _seed_user_sync_profile()
    now = datetime.now(UTC)
    req = RiskEvaluationInput(
        user_id=uuid.uuid4(),
        execution_mode="PAPER",
        underlying_name="NIFTY",
        trading_symbol="NIFTY24500CE",
        instrument_active=True,
        is_eligible_fno=True,
        freeze_quantity=None,
        expiry_date=now.date() + timedelta(days=3),
        lot_size=65,
        side="BUY",
        is_defined_risk=True,
        is_multi_leg=False,
        entry_price=Decimal("100.00"),
        stop_loss_price=Decimal("70.00"),
        target_price=Decimal("160.00"),
        bid_price=Decimal("99.00"),
        ask_price=Decimal("101.00"),
        live_ltp=Decimal("100.00"),
        quote_ts_utc=now + timedelta(seconds=30),
        quote_provenance="LIVE",
        available_funds_inr=Decimal("1000000.00"),
        broker_equity_inr=Decimal("1000000.00"),
        required_margin_per_lot_inr=Decimal("6500.00"),
        margin_is_estimated=True,
        estimated_charges_per_lot_inr=Decimal("50.00"),
        data_quality_score=Decimal("90.00"),
        require_data_quality_score=True,
    )
    out = DeterministicRiskEngine().evaluate(profile, req)
    assert "R03_DATA_FRESHNESS" in out.failed_rules


def _seed_user_sync_profile() -> tuple[None, RiskProfile]:
    return None, RiskProfile(
        user_id=uuid.uuid4(),
        capital_inr=Decimal("1000000.00"),
        risk_per_trade_pct=Decimal("2.00"),
        max_risk_per_trade_pct=Decimal("2.00"),
        scalping_risk_pct=Decimal("2.00"),
        intraday_risk_pct=Decimal("2.00"),
        swing_risk_pct=Decimal("2.00"),
        daily_loss_limit_pct=Decimal("10.00"),
        weekly_loss_limit_pct=Decimal("20.00"),
        max_simultaneous_positions=4,
        consecutive_loss_pause_count=2,
        max_open_exposure_pct=Decimal("40.00"),
        max_bid_ask_spread_pct=Decimal("2.50"),
        allow_naked_short=False,
        allow_averaging_losers=False,
        kill_switch_active=False,
        peak_equity_inr=Decimal("0.00"),
        peak_drawdown_halved=False,
    )
