"""Phase 4 regression tests: expectancy, sleeves, IV/event/heat/Greeks gates, exits, scorecards, reports."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.learning import compute_learning_scoreboard
from app.analytics.reporting import (
    compute_or_apply_monthly_equity_resize,
    format_fno_tax_export_csv,
    generate_indian_fno_tax_export,
    generate_weekly_performance_report,
)
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.core.config import DataProvenance
from app.core.time_utils import IST
from app.models.ai import AIAgentOutput, AIAnalysis, AIModelRun
from app.models.backtest import BacktestMetric, BacktestParameter, BacktestRun
from app.models.market import Instrument
from app.models.market_intel import MarketEventEntry
from app.models.paper import PaperAccount, PaperPosition
from app.models.risk import RiskProfile
from app.models.trading import TradeJournal
from app.models.user import User
from app.paper_trading.engine import PaperTradingEngine
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.exit_discipline import (
    evaluate_0dte_flatten_due,
    evaluate_monthly_roll_exit,
    evaluate_premium_exit_discipline,
)
from app.risk.kill_switch import get_or_create_risk_profile
from app.risk.profit_gates import (
    apply_due_risk_limit_updates,
    classify_strategy_sleeve,
    compute_drawdown_ladder_state,
    compute_portfolio_heat_summary,
    compute_strategy_expectancy_stats,
    evaluate_iv_regime_gate,
    evaluate_short_vol_event_blackout,
)
from app.risk.sizing import calculate_kelly_and_vix_adjusted_lots


def _sample_profile(uid: uuid.UUID, capital_inr: Decimal = Decimal("500000.00")) -> RiskProfile:
    return RiskProfile(
        user_id=uid,
        capital_inr=capital_inr,
        risk_per_trade_pct=Decimal("1.00"),
        max_risk_per_trade_pct=Decimal("1.00"),
        scalping_risk_pct=Decimal("1.00"),
        intraday_risk_pct=Decimal("1.00"),
        swing_risk_pct=Decimal("1.00"),
        daily_loss_limit_pct=Decimal("3.00"),
        weekly_loss_limit_pct=Decimal("6.00"),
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


def _base_p4_input(uid: uuid.UUID, now_utc: datetime, **overrides: object) -> RiskEvaluationInput:
    base: dict[str, object] = {
        "user_id": uid,
        "execution_mode": "PAPER",
        "underlying_name": "NIFTY",
        "trading_symbol": "NIFTY22DEC2625000CE",
        "instrument_active": True,
        "is_eligible_fno": True,
        "expiry_date": now_utc.astimezone(IST).date() + timedelta(days=3),
        "lot_size": 65,
        "freeze_quantity": 1800,
        "side": "BUY",
        "is_defined_risk": True,
        "is_multi_leg": False,
        "entry_price": Decimal("100.00"),
        "stop_loss_price": Decimal("85.00"),
        "target_price": Decimal("135.00"),
        "bid_price": Decimal("99.50"),
        "ask_price": Decimal("100.50"),
        "live_ltp": Decimal("100.00"),
        "quote_ts_utc": now_utc,
        "quote_provenance": DataProvenance.PAPER.value,
        "available_funds_inr": Decimal("500000.00"),
        "broker_equity_inr": Decimal("500000.00"),
        "required_margin_per_lot_inr": Decimal("6500.00"),
        "margin_is_estimated": False,
        "estimated_charges_per_lot_inr": Decimal("40.00"),
        "broker_healthy": True,
        "compliance_gate_passed": True,
        "now_utc": now_utc,
    }
    base.update(overrides)
    return RiskEvaluationInput(**base)  # type: ignore[arg-type]


async def _auth_headers(
    client: AsyncClient, db: AsyncSession, email: str, username: str
) -> tuple[dict[str, str], User]:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={"email": email, "username": username, "full_name": username, "password": "StrongPassword#2026"},
    )
    login = await client.post("/api/v1/auth/login", json={"identifier": username, "password": "StrongPassword#2026"})
    assert login.status_code == 200
    user = await db.scalar(select(User).where(User.username == username))
    assert user is not None
    return {"Authorization": f"Bearer {login.json()['access_token']}"}, user


async def test_phase4_net_expectancy_gate_and_measured_stats(db_session: AsyncSession) -> None:
    user = User(email="p4_ev@aioptions.in", username="p4_ev", full_name="P4 EV", password_hash="x")
    db_session.add(user)
    await db_session.flush()

    profile = await get_or_create_risk_profile(db_session, user.id)
    profile.capital_inr = Decimal("500000.00")
    # Track 2A H7: the long call sizes on premium-at-risk (Rs 6,540/lot),
    # so the per-trade budget must be 2% (Rs 10,000) for 1 lot to size.
    profile.risk_per_trade_pct = Decimal("2.00")
    profile.max_risk_per_trade_pct = Decimal("2.00")
    profile.intraday_risk_pct = Decimal("2.00")
    profile.swing_risk_pct = Decimal("2.00")
    profile.scalping_risk_pct = Decimal("2.00")
    now = datetime(2026, 12, 18, 5, 30, tzinfo=UTC)  # 11:00 IST

    # Seed 12 resolved trades yielding net expectancy = +85 INR (< 15% of 1000 max loss = 150)
    for i in range(12):
        pnl = Decimal("260.00") if i < 6 else Decimal("-90.00")
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY22DEC2625000CE",
                strategy_code="LONG_CALL_MOMENTUM",
                market_regime="BULLISH_TREND",
                outcome_status="WIN" if pnl > 0 else "LOSS",
                net_pnl_inr=pnl,
                charges_inr=Decimal("45.00"),
                slippage_inr=Decimal("10.00"),
                entry_ts=now - timedelta(days=20 - i, minutes=30),
                exit_ts=now - timedelta(days=20 - i),
            )
        )
    # Also seed non-synthetic backtest baseline
    bt = BacktestRun(
        user_id=user.id,
        underlying_name="NIFTY",
        data_source="RECORDED_OPTION_CHAIN_SNAPSHOTS",
        dataset_version="v3",
        software_version="0.2",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 12, 1),
        status="COMPLETED",
        completed_at=now,
        is_synthetic=False,
    )
    db_session.add(bt)
    await db_session.flush()
    db_session.add(BacktestParameter(backtest_run_id=bt.id, strategy_params={"strategy_code": "LONG_CALL_MOMENTUM"}))
    db_session.add(BacktestMetric(backtest_run_id=bt.id, total_trades=35, expectancy_inr=Decimal("220.00")))
    await db_session.commit()

    stats = await compute_strategy_expectancy_stats(db_session, strategy_code="LONG_CALL_MOMENTUM")
    assert stats.source == "HYBRID"
    assert stats.sample_count == 12
    # Conservative min(journal=85, bt=220) == 85
    assert stats.net_expectancy_inr == Decimal("85.00")

    engine = DeterministicRiskEngine()
    # Track 2A C3/H7: per-lot max loss is premium-at-risk
    # 100 * 65 + 40 = 6,540 -> 15% hurdle = 981; 85 fails R16
    blocked = engine.evaluate(
        profile,
        _base_p4_input(
            user.id,
            now,
            net_expectancy_per_lot_inr=stats.net_expectancy_inr,
            require_net_expectancy_gate=True,
        ),
    )
    assert blocked.passed is False
    assert "R16_NET_EXPECTANCY" in blocked.failed_rules

    # Missing EV when gate required -> fail-closed
    missing_ev = engine.evaluate(
        profile,
        _base_p4_input(user.id, now, net_expectancy_per_lot_inr=None, require_net_expectancy_gate=True),
    )
    assert "R16_NET_EXPECTANCY" in missing_ev.failed_rules

    # Above hurdle (EV = 1,100 >= 981) passes R16
    ok_res = engine.evaluate(
        profile,
        _base_p4_input(
            user.id,
            now,
            net_expectancy_per_lot_inr=Decimal("1100.00"),
            require_net_expectancy_gate=True,
        ),
    )
    assert ok_res.passed is True


async def test_phase4_sleeves_iv_regime_and_macro_event_blackout(db_session: AsyncSession) -> None:
    assert classify_strategy_sleeve(strategy_code="IRON_CONDOR", dte_days=28) == "CORE_PREMIUM"
    assert classify_strategy_sleeve(strategy_code="EXPIRY_ZERO_DTE_DECAY", dte_days=0) == "WEEKLY_THETA"
    assert classify_strategy_sleeve(strategy_code="BULL_CALL_SPREAD", dte_days=3) == "DIRECTIONAL"

    # IVP < 30 blocks short-vol; 30-60 halves size; > 60 allows 1.0x
    assert evaluate_iv_regime_gate(is_short_vol=True, iv_percentile=24.0, iv_history_status="VALID")["allowed"] is False
    mid = evaluate_iv_regime_gate(is_short_vol=True, iv_percentile=45.0, iv_history_status="VALID")
    assert mid["allowed"] is True and mid["size_multiplier"] == Decimal("0.50")
    hi = evaluate_iv_regime_gate(is_short_vol=True, iv_percentile=72.0, iv_history_status="VALID")
    assert hi["allowed"] is True and hi["size_multiplier"] == Decimal("1.00")
    # Debit structures allowed in low IVP
    assert evaluate_iv_regime_gate(is_short_vol=False, iv_percentile=15.0, iv_history_status="VALID")["allowed"] is True

    # Short-vol macro blackout within 2 days of RBI MPC
    now = datetime(2026, 12, 18, 5, 30, tzinfo=UTC)  # 2026-12-18 IST
    db_session.add(
        MarketEventEntry(
            title="RBI MPC Policy Decision",
            category="RBI_MPC",
            event_date=date(2026, 12, 20),  # 2 days away
            impact_level="HIGH",
            block_new_trades=True,
            affected_symbols=["NIFTY", "BANKNIFTY"],
            source="CALENDAR",
            is_active=True,
        )
    )
    await db_session.commit()

    blocked_sv, hits = await evaluate_short_vol_event_blackout(
        db_session, as_of_utc=now, underlying_name="NIFTY", is_short_vol=True
    )
    assert blocked_sv is True and len(hits) == 1
    # Explicit event structure bypasses short-vol blackout
    bypass_ev, _ = await evaluate_short_vol_event_blackout(
        db_session,
        as_of_utc=now,
        underlying_name="NIFTY",
        is_short_vol=True,
        is_explicit_event_structure=True,
    )
    assert bypass_ev is False

    # Enforce sleeve budget ceiling (DIRECTIONAL max 25% of 6% portfolio heat = 1.50% * equity = 7,500 on 5L).
    # Open sleeve risk alone (8,000) already breaches the 7,500 ceiling.
    profile = _sample_profile(uuid.uuid4(), capital_inr=Decimal("500000.00"))
    over_sleeve = DeterministicRiskEngine().evaluate(
        profile,
        _base_p4_input(
            profile.user_id,
            now,
            strategy_code="LONG_CALL_MOMENTUM",
            strategy_sleeve="DIRECTIONAL",
            open_risk_items=[
                {
                    "basket_id": "b1",
                    "underlying_name": "BANKNIFTY",
                    "risk_inr": "8000.00",
                    "sleeve": "DIRECTIONAL",
                    "is_short_vol": False,
                    "is_zero_dte": False,
                }
            ],
        ),
    )
    assert "R17_SLEEVE_IV_AND_HEAT" in over_sleeve.failed_rules


def test_phase4_sizing_kelly_heat_and_drawdown_ladder_hysteresis() -> None:
    # Negative or zero Kelly -> 0 lots (no trade)
    zero_k = calculate_kelly_and_vix_adjusted_lots(
        base_lots=4,
        win_rate_pct=30.0,
        reward_to_risk=1.0,
        sample_count=20,
        capital_inr=Decimal("500000"),
        per_lot_loss_inr=Decimal("2000"),
    )
    assert zero_k["adjusted_lots"] == 0
    assert "NON_POSITIVE_KELLY_NO_TRADE" in zero_k["notes"]

    # Positive Quarter-Kelly caps conservatively (55% WR, 1.5 RR -> full Kelly 25%, 1/4 Kelly = 6.25%)
    pos_k = calculate_kelly_and_vix_adjusted_lots(
        base_lots=10,
        win_rate_pct=55.0,
        reward_to_risk=1.5,
        sample_count=25,
        capital_inr=Decimal("100000"),
        per_lot_loss_inr=Decimal("1500"),
    )
    assert 1 <= pos_k["adjusted_lots"] <= 4
    assert pos_k["quarter_kelly_pct"] == pytest.approx(6.25, abs=0.05)

    # Correlated short-vol counted once at full cumulative weight vs 6% heat ceiling
    heat = compute_portfolio_heat_summary(
        [
            {
                "basket_id": "sv1",
                "underlying_name": "NIFTY",
                "risk_inr": "12000",
                "sleeve": "CORE_PREMIUM",
                "is_short_vol": True,
            },
            {
                "basket_id": "sv2",
                "underlying_name": "BANKNIFTY",
                "risk_inr": "12000",
                "sleeve": "CORE_PREMIUM",
                "is_short_vol": True,
            },
        ],
        broker_equity_inr=Decimal("500000"),
        candidate_item={
            "basket_id": None,
            "underlying_name": "FINNIFTY",
            "risk_inr": "8000",
            "sleeve": "CORE_PREMIUM",
            "is_short_vol": True,
        },
    )
    assert Decimal(heat["total_heat_inr"]) == Decimal("32000.00")
    assert heat["projected_heat_pct"] == Decimal("6.40")
    assert heat["within_heat_limit"] is False

    # Drawdown ladder: -2% half, -3% stop day, -6% stop week, -10% peak halve until > -5%
    dd_2pct = compute_drawdown_ladder_state(
        current_equity_inr=Decimal("100000"),
        peak_equity_inr=Decimal("100000"),
        peak_drawdown_halved=False,
        daily_pnl_inr=Decimal("-2100"),
        weekly_pnl_inr=Decimal("-2100"),
    )
    assert dd_2pct["daily_half_size"] is True and dd_2pct["size_multiplier"] == Decimal("0.50")

    dd_3pct = compute_drawdown_ladder_state(
        current_equity_inr=Decimal("100000"),
        peak_equity_inr=Decimal("100000"),
        peak_drawdown_halved=False,
        daily_pnl_inr=Decimal("-3100"),
        weekly_pnl_inr=Decimal("-3100"),
    )
    assert dd_3pct["stop_day"] is True and dd_3pct["trading_halted"] is True

    dd_6pct = compute_drawdown_ladder_state(
        current_equity_inr=Decimal("100000"),
        peak_equity_inr=Decimal("100000"),
        peak_drawdown_halved=False,
        daily_pnl_inr=Decimal("-1000"),
        weekly_pnl_inr=Decimal("-6200"),
    )
    assert dd_6pct["stop_week"] is True and dd_6pct["trading_halted"] is True

    # Peak drawdown -10% triggers halve latch; -7% recovery stays halved; -4.5% clears latch
    dd_10pct = compute_drawdown_ladder_state(
        current_equity_inr=Decimal("89500"),
        peak_equity_inr=Decimal("100000"),
        peak_drawdown_halved=False,
        daily_pnl_inr=Decimal("0"),
        weekly_pnl_inr=Decimal("0"),
    )
    assert dd_10pct["peak_drawdown_halved"] is True and dd_10pct["size_multiplier"] == Decimal("0.50")

    dd_7pct = compute_drawdown_ladder_state(
        current_equity_inr=Decimal("93000"),
        peak_equity_inr=Decimal("100000"),
        peak_drawdown_halved=True,
        daily_pnl_inr=Decimal("0"),
        weekly_pnl_inr=Decimal("0"),
    )
    assert dd_7pct["peak_drawdown_halved"] is True and dd_7pct["size_multiplier"] == Decimal("0.50")

    dd_4pct = compute_drawdown_ladder_state(
        current_equity_inr=Decimal("95500"),
        peak_equity_inr=Decimal("100000"),
        peak_drawdown_halved=True,
        daily_pnl_inr=Decimal("0"),
        weekly_pnl_inr=Decimal("0"),
    )
    assert dd_4pct["peak_drawdown_halved"] is False and dd_4pct["size_multiplier"] == Decimal("1.00")


async def test_phase4_risk_limit_next_session_activation_and_portfolio_stress_gate(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers, user = await _auth_headers(client, db_session, "p4_hm@aioptions.in", "p4_hm")
    profile = await get_or_create_risk_profile(db_session, user.id)
    profile.capital_inr = Decimal("500000.00")
    profile.pending_risk_limits = {"risk_per_trade_pct": "0.80"}
    profile.pending_limits_effective_date = date(2026, 12, 21)
    await db_session.commit()

    # Before effective date -> stays old limit; on/after -> activates
    assert await apply_due_risk_limit_updates(db_session, profile, today_ist=date(2026, 12, 18)) is False
    assert profile.risk_per_trade_pct == Decimal("0.50")
    assert await apply_due_risk_limit_updates(db_session, profile, today_ist=date(2026, 12, 21)) is True
    assert profile.risk_per_trade_pct == Decimal("0.80")
    assert profile.pending_risk_limits is None
    await db_session.commit()

    # Portfolio heatmap exposes Phase 4 stress_panel, portfolio_heat, sleeves, drawdown_ladder
    hm = await client.get("/api/v1/portfolio/heatmap", headers=headers)
    assert hm.status_code == 200
    body = hm.json()
    assert "stress_panel" in body
    scen_names = {s["scenario"] for s in body["stress_panel"]["scenarios"]}
    assert {"SPOT_-5PCT", "SPOT_-3PCT", "SPOT_+3PCT", "VOL_+10PTS", "GAP_THROUGH_STOP_2.25X"}.issubset(scen_names)
    assert set(body["portfolio_heat"]["sleeves"].keys()) == {"CORE_PREMIUM", "WEEKLY_THETA", "DIRECTIONAL"}
    assert "drawdown_ladder" in body

    # Portfolio Greek & stress limit rejection in RiskEngine
    now = datetime(2026, 12, 18, 5, 30, tzinfo=UTC)
    greek_fail = DeterministicRiskEngine().evaluate(
        profile,
        _base_p4_input(
            user.id,
            now,
            portfolio_net_delta=490.0,
            candidate_net_delta_per_lot=35.0,
            require_portfolio_stress_gate=True,
        ),
    )
    assert "R18_PORTFOLIO_GREEKS_AND_STRESS" in greek_fail.failed_rules


async def test_phase4_exit_discipline_credit_monthly_0dte_and_profit_lock(db_session: AsyncSession) -> None:
    now_1516_ist = datetime(2026, 12, 18, 15, 16, tzinfo=IST)
    today_d = now_1516_ist.date()

    # 1. 0DTE 13:30 entry cutoff & 15:15 flatten
    late_uid = uuid.uuid4()
    late_0dte_eval = DeterministicRiskEngine().evaluate(
        _sample_profile(late_uid, capital_inr=Decimal("500000.00")),
        _base_p4_input(
            late_uid,
            datetime(2026, 12, 18, 13, 35, tzinfo=IST).astimezone(UTC),
            expiry_date=today_d,
            enforce_0dte_cutoff=True,
        ),
    )
    assert "R19_DRAWDOWN_AND_0DTE_DISCIPLINE" in late_0dte_eval.failed_rules
    assert evaluate_0dte_flatten_due(today_d, now_1516_ist) is True
    assert evaluate_0dte_flatten_due(today_d, datetime(2026, 12, 18, 15, 14, tzinfo=IST)) is False

    # 2. Credit exits: 50% credit profit, 2x credit loss, short-strike touch, leg delta > 0.30, monthly 21 DTE roll
    ic_legs = [
        {
            "side": "SELL",
            "option_type": "PE",
            "strike_price": Decimal("24800"),
            "expiry_date": today_d + timedelta(days=10),
            "quantity": 65,
            "entry_price": Decimal("80.00"),
            "current_price": Decimal("40.00"),
        },
        {
            "side": "BUY",
            "option_type": "PE",
            "strike_price": Decimal("24600"),
            "expiry_date": today_d + timedelta(days=10),
            "quantity": 65,
            "entry_price": Decimal("30.00"),
            "current_price": Decimal("15.00"),
        },
    ]  # Net credit = (80-30)*65 = 3250 INR -> 50% target = 1625, 2x loss = -3250
    assert (
        evaluate_premium_exit_discipline(
            strategy_code="BULL_PUT_SPREAD",
            legs_meta=ic_legs,
            spot_price=Decimal("25150"),
            net_pnl_inr=Decimal("1650.00"),
            now_ist=now_1516_ist,
        )
        == "CREDIT_50PCT_PROFIT_EXIT"
    )
    assert (
        evaluate_premium_exit_discipline(
            strategy_code="BULL_PUT_SPREAD",
            legs_meta=ic_legs,
            spot_price=Decimal("25150"),
            net_pnl_inr=Decimal("-3300.00"),
            now_ist=now_1516_ist,
        )
        == "2X_CREDIT_LOSS_EXIT"
    )
    assert (
        evaluate_premium_exit_discipline(
            strategy_code="BULL_PUT_SPREAD",
            legs_meta=ic_legs,
            spot_price=Decimal("24795"),  # Touched short 24800 PE
            net_pnl_inr=Decimal("-400.00"),
            now_ist=now_1516_ist,
        )
        == "SHORT_STRIKE_TOUCH_EXIT"
    )
    # Near ATM short 25100 PE with spot 25140 -> delta > 0.30 before touch.
    # Anchor expiry to the fixed now_ist (2026-12-18) so DTE stays 5 days across dates.
    fixed_now_ist = datetime(2026, 12, 18, 11, 0, tzinfo=IST)
    delta_legs = [
        {
            "side": "SELL",
            "option_type": "PE",
            "strike_price": Decimal("25100"),
            "expiry_date": fixed_now_ist.date() + timedelta(days=5),
            "quantity": 65,
            "entry_price": Decimal("120.00"),
            "current_price": Decimal("135.00"),
        },
        {
            "side": "BUY",
            "option_type": "PE",
            "strike_price": Decimal("24900"),
            "expiry_date": fixed_now_ist.date() + timedelta(days=5),
            "quantity": 65,
            "entry_price": Decimal("50.00"),
            "current_price": Decimal("55.00"),
        },
    ]
    assert (
        evaluate_premium_exit_discipline(
            strategy_code="BULL_PUT_SPREAD",
            legs_meta=delta_legs,
            spot_price=Decimal("25135"),
            net_pnl_inr=Decimal("-500.00"),
            now_ist=fixed_now_ist,
        )
        == "SHORT_LEG_DELTA_BREACH_EXIT"
    )
    assert (
        evaluate_monthly_roll_exit(
            holding_mode="SWING",
            expiry_date=date(2027, 1, 8),
            opened_at_utc=datetime(2026, 12, 5, 4, 0, tzinfo=UTC),
            now_ist=datetime(2026, 12, 18, 11, 0, tzinfo=IST),  # 21 DTE remaining
            net_pnl_inr=Decimal("200.00"),
            net_credit_inr=Decimal("4000.00"),
        )
        == "MONTHLY_21DTE_ROLL_EXIT"
    )

    # 3. Verify progressive profit-lock on directional BUY remains intact
    user = User(email="p4_plock@aioptions.in", username="p4_plock", full_name="Lock", password_hash="x")
    db_session.add(user)
    await db_session.flush()
    acc = PaperAccount(user_id=user.id, initial_capital_inr=Decimal("500000"), cash_balance_inr=Decimal("490000"))
    db_session.add(acc)
    await db_session.flush()
    inst = Instrument(
        exchange="NFO",
        token="OPT100",
        trading_symbol="NIFTY22DEC2625000CE",
        underlying_name="NIFTY",
        instrument_type="OPT",
        option_type="CE",
        strike_price=Decimal("25000"),
        expiry_date=date(2026, 12, 22),
        lot_size=65,
        is_eligible_fno=True,
        is_active=True,
    )
    db_session.add(inst)
    pos = PaperPosition(
        paper_account_id=acc.id,
        underlying_name="NIFTY",
        strategy_code="LONG_CALL_MOMENTUM",
        holding_mode="INTRADAY",
        trading_symbol="NIFTY22DEC2625000CE",
        symbol_token="OPT100",
        side="BUY",
        quantity=65,
        average_entry_price=Decimal("100.00"),
        current_price=Decimal("100.00"),
        initial_stop_loss_price=Decimal("80.00"),
        stop_loss_price=Decimal("80.00"),
        target_price=Decimal("140.00"),
        status="OPEN",
        expiry_date=date(2026, 12, 22),
    )
    db_session.add(pos)
    await db_session.commit()

    pe = PaperTradingEngine(MockBrokerAdapter())

    async def fake_ltps(_db, _positions, **_kw):
        return {pos.id: Decimal("120.00")}  # +1.0R >= +0.90R -> triggers Stage 2 breakeven lock

    pe._resolve_open_position_ltps = fake_ltps  # type: ignore[method-assign]
    await pe.monitor_open_positions(
        db_session, user_id=user.id, now_override_utc=datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    )
    await db_session.refresh(pos)
    assert pos.breakeven_triggered is True
    assert pos.stop_loss_price > Decimal("100.00")


async def test_phase4_agent_scorecards_advisory_demotion_and_reports_tax_export(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers, user = await _auth_headers(client, db_session, "p4_rep@aioptions.in", "p4_rep")
    # Anchor seeded trades to current UTC so /api/v1/reports/weekly?days=7 always captures all 16.
    now = datetime.now(UTC)

    # Seed 16 agent calls for microstructure_trap. Under A1, adaptive demotion
    # requires >=100 settled observations, so 16 unsettled calls must NOT demote.
    for i in range(16):
        t_ts = now - timedelta(hours=2 * (i + 1))
        run = AIModelRun(
            correlation_id=str(uuid.uuid4()),
            underlying_name="NIFTY",
            trigger_reason="SCAN",
            status="COMPLETED",
        )
        db_session.add(run)
        await db_session.flush()
        db_session.add(
            AIAnalysis(
                run_id=run.id,
                instrument="NIFTY",
                market_regime="BULLISH_TREND",
                bias="BULLISH",
                confidence=72,
                data_quality="VALID",
                decision="CANDIDATE",
                explanation="test",
                structured_payload={},
                input_data_ts=t_ts,
                created_at=t_ts,
            )
        )
        db_session.add(
            AIAgentOutput(
                run_id=run.id,
                agent_key="microstructure_trap",
                model_id="mock",
                prompt_version="v1.0.0",
                status="COMPLETED",
                validation_status="VALID",
                # Wrong directional call on every trade except 2 (12.5% hit rate < 50% baseline)
                output_payload={
                    "bias": "BEARISH" if i >= 2 else "BULLISH",
                    "vetoed_strategy_codes": ["LONG_CALL_MOMENTUM"],
                },
            )
        )
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY22DEC2625000CE",
                strategy_code="LONG_CALL_MOMENTUM",
                market_regime="BULLISH_TREND",
                outcome_status="WIN",
                net_pnl_inr=Decimal("1000.00"),
                charges_inr=Decimal("80.00"),
                slippage_inr=Decimal("20.00"),
                entry_ts=t_ts + timedelta(minutes=5),
                exit_ts=t_ts + timedelta(minutes=25),
                decision_snapshot={"direction": "BULLISH"},
            )
        )
    await db_session.commit()

    sb = await compute_learning_scoreboard(db_session, lookback_days=45)
    assert "microstructure_trap" not in sb["advisory_only_agents"]
    trap_row = next(a for a in sb["agents"] if a["agent_key"] == "microstructure_trap")
    assert trap_row["calls"] == 16
    assert trap_row["settled_observations"] == 0
    assert trap_row["advisory_only"] is False
    assert trap_row["adaptive_weight_multiplier"] == 1.0
    assert trap_row["status_tier"] in {"CALIBRATING", "INSUFFICIENT_SAMPLE"}
    assert trap_row["veto_precision_status"] == "UNAVAILABLE"

    sc_res = await client.get("/api/v1/ai/agents/scorecards", headers=headers)
    assert sc_res.status_code == 200
    assert "microstructure_trap" not in sc_res.json()["advisory_only_agents"]

    # Weekly report: gross=1100*16=17600, costs=(80+20)*16=1600 -> cost ratio ~9.09% < 25%
    wk_res = await client.get("/api/v1/reports/weekly?days=7", headers=headers)
    assert wk_res.status_code == 200
    wk = wk_res.json()
    assert wk["total_trades"] == 16
    assert wk["within_cost_target"] is True
    assert wk["cost_ratio_pct"] < 25.0

    # Monthly resize requires confirmed=true, then resizes capital to realized equity
    prev_res = await client.get("/api/v1/reports/monthly-resize/preview", headers=headers)
    assert prev_res.status_code == 200
    assert Decimal(prev_res.json()["realized_equity_inr"]) == Decimal("66000.00")

    unconf = await client.post("/api/v1/reports/monthly-resize", headers=headers, json={"confirmed": False})
    assert unconf.status_code == 422
    app_res = await client.post("/api/v1/reports/monthly-resize", headers=headers, json={"confirmed": True})
    assert app_res.status_code == 200
    assert app_res.json()["applied"] is True
    assert Decimal(app_res.json()["realized_equity_inr"]) == Decimal("66000.00")

    # Tax export JSON & CSV (FY 2026-27 non-speculative F&O Sec 43(5))
    tx_json = await client.get("/api/v1/reports/tax-export?financial_year=2026-27&format=json", headers=headers)
    assert tx_json.status_code == 200
    tx_body = tx_json.json()
    assert tx_body["tax_classification"] == "NON_SPECULATIVE_BUSINESS_INCOME_SEC_43_5"
    assert Decimal(tx_body["net_non_speculative_business_income_inr"]) == Decimal("16000.00")
    assert Decimal(tx_body["icai_fno_turnover_inr"]) == Decimal("17600.00")

    tx_csv = await client.get("/api/v1/reports/tax-export?financial_year=2026-27&format=csv", headers=headers)
    assert tx_csv.status_code == 200
    assert "NON_SPECULATIVE_BUSINESS_INCOME_SEC_43_5" in tx_csv.text
    assert "LONG_CALL_MOMENTUM" in tx_csv.text

    # Silence unused helper imports check cleanly while asserting programmatic parity
    prog_wk = await generate_weekly_performance_report(db_session, user_id=user.id, days=7, now_utc=now)
    assert prog_wk["total_trades"] == 16
    prog_resize = await compute_or_apply_monthly_equity_resize(db_session, user_id=user.id, apply_resize=False)
    assert "realized_equity_inr" in prog_resize
    prog_tax = await generate_indian_fno_tax_export(db_session, user_id=user.id, financial_year="2026-27")
    assert "Financial Year" in format_fno_tax_export_csv(prog_tax)
