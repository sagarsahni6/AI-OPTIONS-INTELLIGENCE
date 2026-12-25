"""Paper-execution gate fixes (2026-12-23).

Covers: scanner applying due queued risk-limit updates, credit wings fitted
against the sleeve-capped sizing budget, auto-trade-disabled visibility +
shadow recording while disabled, and same-owner lease re-acquire.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.core.locks import clear_local_locks, release_lease, try_acquire_lease
from app.core.time_utils import IST, utc_now
from app.models.risk import RiskProfile
from app.models.shadow import ShadowCandidate
from app.models.user import User, UserSetting
from app.notifications import scanner as scanner_mod
from app.paper_trading.auto_trader import get_auto_trade_status, maybe_auto_trade_for_user
from app.risk.profit_gates import sleeve_capped_risk_pct
from app.risk.sizing import calculate_multi_leg_size
from app.strategies.engine import StrategyEngine


async def _make_user(db_session, suffix: str) -> User:
    user = User(
        email=f"paperfix-{suffix}@example.com",
        username=f"paperfix_{suffix}",
        full_name="Paper Fix",
        password_hash="x",
        role="TRADER",
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()
    return user


# --- Fix 1: scanner applies due queued risk-limit updates -------------------


@pytest.mark.asyncio
async def test_scan_path_applies_due_queued_capital_update(db_session, monkeypatch) -> None:
    user = await _make_user(db_session, "scan")
    today_ist = utc_now().astimezone(IST).date()
    profile = RiskProfile(
        user_id=user.id,
        capital_inr=Decimal("50000.00"),
        risk_per_trade_pct=Decimal("1.00"),
        max_risk_per_trade_pct=Decimal("1.00"),
        pending_risk_limits={"capital_inr": "1000000.00"},
        pending_limits_effective_date=today_ist,
    )
    db_session.add(profile)
    await db_session.commit()

    captured: dict = {}

    class _StubEngine:
        def __init__(self, broker) -> None:  # noqa: ANN001
            pass

        async def generate_candidates(self, db, **kwargs):  # noqa: ANN001, ANN202
            captured.update(kwargs)
            return {"candidates": [], "market_regime": "SIDEWAYS_RANGE", "spot_price": "24500"}

    async def _empty(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        return {}

    async def _empty_list(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        return []

    monkeypatch.setattr(scanner_mod, "StrategyEngine", _StubEngine)
    monkeypatch.setattr(scanner_mod, "MultiAgentOrchestrator", lambda broker: object())
    monkeypatch.setattr(scanner_mod, "get_broker_adapter", lambda: MockBrokerAdapter())
    monkeypatch.setattr(scanner_mod, "sync_strategy_catalog", _empty)
    monkeypatch.setattr(scanner_mod, "get_intel_context", _empty)
    monkeypatch.setattr(scanner_mod, "get_market_pulse", _empty)
    monkeypatch.setattr(scanner_mod, "compute_learning_scoreboard", _empty)
    monkeypatch.setattr(scanner_mod, "record_regime_lab_snapshot_from_context", _empty)
    monkeypatch.setattr(scanner_mod, "notify_from_strategy_candidates", _empty_list)

    from app.core.config import TradingMode, apply_runtime_overrides, get_settings

    orig = get_settings()
    try:
        apply_runtime_overrides(
            trading_mode=TradingMode.PAPER, broker_adapter="mock", live_execution_enabled=False
        )
        out = await scanner_mod.run_trade_suggestion_scan(
            instruments=["NIFTY"], force=True, target_user_id=user.id, db=db_session
        )
    finally:
        apply_runtime_overrides(
            trading_mode=orig.trading_mode,
            broker_adapter=orig.broker_adapter,
            live_execution_enabled=orig.live_execution_enabled,
        )
    assert out["scanned_instruments"] == ["NIFTY"]
    # Scanner explicitly requests the paper-only EV calibration.
    assert captured["execution_mode"] == "PAPER"
    # The scan itself activated the queued raise and sized against it.
    assert captured["capital_inr"] == Decimal("1000000.00")
    refreshed = await db_session.scalar(select(RiskProfile).where(RiskProfile.user_id == user.id))
    assert refreshed.capital_inr == Decimal("1000000.00")
    assert refreshed.pending_risk_limits is None
    assert refreshed.pending_limits_effective_date is None


# --- Fix 2: wings fitted to the sleeve-capped sizing budget -----------------


def test_sleeve_capped_risk_pct_matches_sizing_caps() -> None:
    # ₹10L STANDARD at 1%: premium sleeve caps at 0.50%, debit at 1.00%.
    assert sleeve_capped_risk_pct(eff_risk_pct=Decimal("1.00"), is_short_vol=True, dte_days=2) == Decimal("0.50")
    assert sleeve_capped_risk_pct(eff_risk_pct=Decimal("1.00"), is_short_vol=False, dte_days=2) == Decimal("1.00")
    # 0DTE debit also caps at 0.50%; IV halving scales the capped pct.
    assert sleeve_capped_risk_pct(eff_risk_pct=Decimal("1.00"), is_short_vol=False, dte_days=0) == Decimal("0.50")
    assert sleeve_capped_risk_pct(
        eff_risk_pct=Decimal("1.00"),
        is_short_vol=True,
        dte_days=2,
        iv_size_multiplier=Decimal("0.50"),
    ) == Decimal("0.25")
    # A profile pct below the sleeve cap is untouched.
    assert sleeve_capped_risk_pct(eff_risk_pct=Decimal("0.30"), is_short_vol=True, dte_days=2) == Decimal("0.30")


def test_bull_put_wing_fitted_to_premium_sleeve_budget_sizes_one_lot() -> None:
    svc = StrategyEngine.__new__(StrategyEngine)

    def _row(strike: int, bid: str) -> dict:
        return {
            "strike_price": Decimal(strike),
            "PE": {
                "bid_price": Decimal(bid),
                "ask_price": Decimal(bid) + Decimal("1"),
                "ltp": Decimal(bid),
                "lot_size": 65,
                "delta": Decimal("-0.25"),
                "trading_symbol": f"NIFTY{strike}PE",
                "token": str(strike),
            },
        }

    strikes = [_row(25300, "11"), _row(25350, "16"), _row(25400, "22"), _row(25450, "30"), _row(25500, "40")]
    short_row = strikes[3]  # 25450 PE short
    expiry = date(2026, 12, 29)

    # Old behaviour: fit to the full 1% budget (₹10,000) -> 150pt wing whose
    # max loss exceeds the ₹5,000 premium sleeve budget -> 0 lots.
    wide = svc._fit_credit_spread_to_budget(strikes, short_row, "PE", expiry, -1, Decimal("10000"))
    assert wide is not None
    wide_width = abs(wide[0].strike_price - wide[1].strike_price)
    wide_max_loss = (wide_width - (wide[0].entry_price - wide[1].entry_price)) * Decimal(65)
    assert wide_max_loss > Decimal("5000")

    # New behaviour: fit to the sleeve-capped budget -> narrower wing that
    # fits ₹5,000 and sizes >= 1 lot at ₹10L / 0.50%.
    sleeve_pct = sleeve_capped_risk_pct(eff_risk_pct=Decimal("1.00"), is_short_vol=True, dte_days=2)
    sleeve_budget = (Decimal("1000000") * sleeve_pct / Decimal("100")).quantize(Decimal("0.01"))
    assert sleeve_budget == Decimal("5000.00")
    fitted = svc._fit_credit_spread_to_budget(strikes, short_row, "PE", expiry, -1, sleeve_budget)
    assert fitted is not None
    width = abs(fitted[0].strike_price - fitted[1].strike_price)
    max_loss = (width - (fitted[0].entry_price - fitted[1].entry_price)) * Decimal(65)
    assert max_loss <= sleeve_budget
    sizing = calculate_multi_leg_size(
        capital_inr=Decimal("1000000"),
        risk_pct=sleeve_pct,
        max_loss_per_lot_inr=max_loss,
        lot_size=65,
    )
    assert sizing.lots >= 1


# --- Fixes 3+4: disabled auto-trade is visible and records shadow -----------


def _shadow_record(ref: str) -> dict:
    expiry = (utc_now().astimezone(IST).date() + timedelta(days=3)).isoformat()
    return {
        "candidate_id": ref,
        "strategy_code": "BULL_PUT_SPREAD",
        "underlying_name": "NIFTY",
        "direction": "BULLISH",
        "quality_score": "72.50",
        "status": "CANDIDATE",
        "capital_feasible": True,
        "suggested_lots": 1,
        "max_loss_per_lot_inr": "2795.00",
        "max_profit_per_lot_inr": "455.00",
        "expected_value_inr": "120.00",
        "prob_of_profit_pct": "74.00",
        "reward_to_risk": "0.16",
        "stop_loss_price": "14.00",
        "target_price": "3.50",
        "holding_mode": "INTRADAY",
        "legs": [
            {
                "trading_symbol": "NIFTY25450PE",
                "option_type": "PE",
                "side": "SELL",
                "strike_price": "25450",
                "expiry_date": expiry,
                "lot_size": 65,
                "lots": 1,
                "entry_price": "30.00",
            },
            {
                "trading_symbol": "NIFTY25400PE",
                "option_type": "PE",
                "side": "BUY",
                "strike_price": "25400",
                "expiry_date": expiry,
                "lot_size": 65,
                "lots": 1,
                "entry_price": "23.00",
            },
        ],
        "veto_reasons": [],
        "entry_rule_failures": [],
        "score_breakdown": {"min_leg_liquidity_score": 80.0},
    }


@pytest.mark.asyncio
async def test_disabled_auto_trade_persists_summary_and_records_shadow(db_session) -> None:
    user = await _make_user(db_session, "disabled")
    db_session.add(
        RiskProfile(
            user_id=user.id,
            capital_inr=Decimal("1000000.00"),
            risk_per_trade_pct=Decimal("1.00"),
            max_risk_per_trade_pct=Decimal("1.00"),
        )
    )
    await db_session.commit()

    broker = MockBrokerAdapter()
    record = _shadow_record(f"paperfix-{uuid.uuid4().hex[:12]}")
    # No auto-trade config row -> enabled defaults to False.
    res = await maybe_auto_trade_for_user(
        db_session,
        broker=broker,
        user_id=user.id,
        candidates_by_symbol={"NIFTY": [record]},
        ai_results=[],
        trigger_source="SCANNER",
    )
    assert res["enabled"] is False
    assert res["executed"] == []
    assert res["summary"] == "Auto-trade disabled"
    assert res["skipped"][0]["status"] == "SKIPPED_DISABLED"

    status = await get_auto_trade_status(db_session, user.id)
    assert status["last_summary"] == "Auto-trade disabled"
    assert status["last_run_at"] is not None
    assert status["recent_actions"][0]["reason"] == "Auto-trade disabled"

    rows = list(
        (
            await db_session.scalars(
                select(ShadowCandidate).where(ShadowCandidate.user_id == user.id)
            )
        ).all()
    )
    assert len(rows) == 1
    assert rows[0].strategy_code == "BULL_PUT_SPREAD"
    assert rows[0].source == "PAPER"

    # A repeat scan of the same setup dedupes instead of inserting again.
    await maybe_auto_trade_for_user(
        db_session,
        broker=broker,
        user_id=user.id,
        candidates_by_symbol={"NIFTY": [record]},
        ai_results=[],
        trigger_source="SCANNER",
    )
    rows = list(
        (
            await db_session.scalars(
                select(ShadowCandidate).where(ShadowCandidate.user_id == user.id)
            )
        ).all()
    )
    assert len(rows) == 1

    state = await db_session.scalar(
        select(UserSetting).where(
            UserSetting.user_id == user.id,
            UserSetting.setting_key == "paper_auto_trade_state",
        )
    )
    assert state is not None
    assert state.setting_value["last_summary"] == "Auto-trade disabled"


# --- Fix 5: same-owner lease re-acquire -------------------------------------


@pytest.mark.asyncio
async def test_lease_same_owner_reacquire_refreshes_other_owner_refused(monkeypatch) -> None:
    clear_local_locks()

    async def _no_redis():  # noqa: ANN202
        return None

    monkeypatch.setattr("app.core.locks.get_redis", _no_redis)
    try:
        assert await try_acquire_lease("loop:scanner", "owner-a", ttl_seconds=200) is True
        # Own lease must not self-block the next loop iteration.
        assert await try_acquire_lease("loop:scanner", "owner-a", ttl_seconds=200) is True
        # Cross-process exclusion intact for a different owner.
        assert await try_acquire_lease("loop:scanner", "owner-b", ttl_seconds=200) is False
        await release_lease("loop:scanner", "owner-a")
        assert await try_acquire_lease("loop:scanner", "owner-b", ttl_seconds=200) is True
    finally:
        clear_local_locks()


@pytest.mark.asyncio
async def test_lease_redis_same_owner_reacquire(monkeypatch) -> None:
    fakeredis = pytest.importorskip("fakeredis.aioredis")
    fake = fakeredis.FakeRedis(decode_responses=True)

    async def _fake_redis():  # noqa: ANN202
        return fake

    monkeypatch.setattr("app.core.locks.get_redis", _fake_redis)
    assert await try_acquire_lease("loop:scanner", "owner-a", ttl_seconds=200) is True
    assert await try_acquire_lease("loop:scanner", "owner-a", ttl_seconds=200) is True
    assert await try_acquire_lease("loop:scanner", "owner-b", ttl_seconds=200) is False
    await release_lease("loop:scanner", "owner-a")
    assert await try_acquire_lease("loop:scanner", "owner-b", ttl_seconds=200) is True
