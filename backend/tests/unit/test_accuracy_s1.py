"""S1 accuracy/profit upgrades: honest POP/EV, cost gate, small-account profile,
regime shrinkage, calibration wiring, broker SL simulation, condor adjustment."""

from __future__ import annotations

import sys
import types
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest

from app.analytics.payoff import OptionLegSpec, compute_breakeven_pop_pct
from app.core.time_utils import utc_now
from app.models.trading import TradeJournal
from app.models.user import User
from app.paper_trading.engine import simulate_broker_sl_fill
from app.risk.profit_gates import (
    StrategyExpectancyStats,
    apply_small_account_preset,
    apply_standard_preset,
    compute_regime_conditional_expectancy,
    evaluate_calibrated_expectancy_gate,
    evaluate_cost_coverage_gate,
    is_small_account_profile,
)
from app.strategies.adjustment import evaluate_condor_adjustment
from app.strategies.engine import StrategyEngine
from app.strategies.registry import STRATEGY_BY_CODE
from app.strategies.scoring import QuantEdgeContext, score_strategy_candidate

SPOT = Decimal("24500")
T_YEARS = Decimal("0.02")
VOL = Decimal("14.0")


def _leg(option_type: str, side: str, strike: str, premium: str, qty: int = 65) -> OptionLegSpec:
    return OptionLegSpec(
        option_type=option_type, side=side, strike=Decimal(strike), premium=Decimal(premium), quantity=qty
    )


# --- Item 2: breakeven POP ---------------------------------------------------


def test_pop_single_leg_buy_uses_breakeven_not_itm() -> None:
    legs = [_leg("CE", "BUY", "24500", "120")]
    pop = compute_breakeven_pop_pct(legs=legs, spot_price=SPOT, vol_pct=VOL, t_expiry_years=T_YEARS)
    assert pop is not None
    # ATM call: P(ITM) ~= 50%, but breakeven is strike+premium so POP < 50%.
    assert Decimal("30") < pop < Decimal("50")


def test_pop_debit_spread_between_legs() -> None:
    legs = [_leg("CE", "BUY", "24500", "120"), _leg("CE", "SELL", "24600", "75")]
    pop = compute_breakeven_pop_pct(legs=legs, spot_price=SPOT, vol_pct=VOL, t_expiry_years=T_YEARS)
    assert pop is not None
    assert Decimal("30") < pop < Decimal("60")


def test_pop_credit_condor_high() -> None:
    legs = [
        _leg("PE", "BUY", "24200", "12"),
        _leg("PE", "SELL", "24350", "32"),
        _leg("CE", "SELL", "24650", "30"),
        _leg("CE", "BUY", "24800", "11"),
    ]
    pop = compute_breakeven_pop_pct(legs=legs, spot_price=SPOT, vol_pct=Decimal("10"), t_expiry_years=Decimal("0.005"))
    assert pop is not None
    assert pop > Decimal("60")


def test_pop_unavailable_without_vol_or_for_futures() -> None:
    legs = [_leg("CE", "BUY", "24500", "120")]
    assert compute_breakeven_pop_pct(legs=legs, spot_price=SPOT, vol_pct=None, t_expiry_years=T_YEARS) is None
    fut = [_leg("FUT", "BUY", "24500", "0")]
    assert compute_breakeven_pop_pct(legs=fut, spot_price=SPOT, vol_pct=VOL, t_expiry_years=T_YEARS) is None


def test_engine_pop_pair_is_none_not_fabricated() -> None:
    svc = StrategyEngine.__new__(StrategyEngine)
    legs = [_leg("CE", "BUY", "24500", "120")]
    _greeks, pop = svc._compute_portfolio_greeks_and_pop(
        [],
        "PAIR_RELATIVE_STRENGTH_SPREAD",
        payoff_legs=legs,
        spot_price=SPOT,
        vol_pct=VOL,
        t_expiry_years=T_YEARS,
        estimated_charges_inr=Decimal("50"),
    )
    assert pop is None


# --- Item 5: cost-coverage gate ----------------------------------------------


def test_cost_coverage_gate_pass_and_fail_with_numbers() -> None:
    passed, ratio, detail = evaluate_cost_coverage_gate(
        round_trip_charges_inr=Decimal("120"), slippage_estimate_inr=Decimal("80"), target_profit_inr=Decimal("2000")
    )
    assert passed is True
    assert ratio == Decimal("0.1400")

    passed, ratio, detail = evaluate_cost_coverage_gate(
        round_trip_charges_inr=Decimal("240"), slippage_estimate_inr=Decimal("300"), target_profit_inr=Decimal("2000")
    )
    assert passed is False
    assert "COST_COVERAGE_TOO_LOW" in detail
    assert "840.00" in detail  # 240 + 2*300


def test_cost_coverage_gate_missing_target_fails_honestly() -> None:
    passed, ratio, detail = evaluate_cost_coverage_gate(
        round_trip_charges_inr=Decimal("10"), slippage_estimate_inr=Decimal("10"), target_profit_inr=None
    )
    assert passed is False
    assert ratio is None
    assert "target_profit_unavailable" in detail


def _score_with_ctx(ctx: QuantEdgeContext):
    spec = STRATEGY_BY_CODE["BULL_PUT_SPREAD"]
    return score_strategy_candidate(
        spec=spec,
        market_regime="RANGE_BOUND",
        legs=[],
        reward_to_risk=Decimal("0.40"),
        atm_iv_pct=Decimal("14"),
        hv_20_pct=Decimal("12"),
        quant_context=ctx,
    )


def test_scoring_veto_cost_coverage() -> None:
    ctx = QuantEdgeContext(
        expected_value_inr=Decimal("500"),
        max_loss_per_lot_inr=Decimal("2000"),
        min_expectancy_ratio=Decimal("0.15"),
        cost_coverage_ratio=Decimal("0.30"),
        round_trip_cost_inr=Decimal("600"),
        target_profit_inr=Decimal("2000"),
    )
    result = _score_with_ctx(ctx)
    assert "COST_COVERAGE_TOO_LOW" in result.breakdown["veto_reasons"]


def test_scoring_veto_expectancy_unavailable() -> None:
    ctx = QuantEdgeContext(expected_value_inr=None, max_loss_per_lot_inr=Decimal("2000"))
    result = _score_with_ctx(ctx)
    assert "EXPECTANCY_UNAVAILABLE" in result.breakdown["veto_reasons"]


def test_scoring_veto_calibrated_ev_below_hurdle() -> None:
    ctx = QuantEdgeContext(
        expected_value_inr=Decimal("500"),
        max_loss_per_lot_inr=Decimal("2000"),
        min_expectancy_ratio=Decimal("0.15"),
        calibration_status="AVAILABLE",
        calibrated_probability=Decimal("0.40"),
        calibrated_ev_inr=Decimal("100"),
    )
    result = _score_with_ctx(ctx)
    assert "CALIBRATED_EV_BELOW_HURDLE" in result.breakdown["veto_reasons"]


# --- Item 6: small-account profile --------------------------------------------


def test_small_account_preset_values() -> None:
    from app.models.risk import RiskProfile

    profile = RiskProfile(user_id=uuid.uuid4())
    assert is_small_account_profile(profile) is False
    apply_small_account_preset(profile)
    assert profile.profile_tier == "SMALL_ACCOUNT"
    assert profile.max_risk_per_trade_pct == Decimal("2.00")
    assert profile.daily_loss_limit_pct == Decimal("4.00")
    assert profile.max_simultaneous_positions == 2
    assert is_small_account_profile(profile) is True
    apply_standard_preset(profile)
    assert profile.profile_tier == "STANDARD"
    assert profile.max_risk_per_trade_pct == Decimal("1.00")
    assert profile.risk_per_trade_pct == Decimal("0.50")


def test_small_account_wing_width_cap() -> None:
    svc = StrategyEngine.__new__(StrategyEngine)

    def _row(strike: int, premium: str) -> dict:
        return {
            "strike_price": Decimal(strike),
            "PE": {
                "bid_price": Decimal(premium),
                "ask_price": Decimal(premium) + Decimal("1"),
                "ltp": Decimal(premium),
                "lot_size": 65,
                "delta": Decimal("-0.25"),
                "trading_symbol": f"NIFTY{strike}PE",
                "token": str(strike),
            },
        }

    strikes = [_row(24300, "18"), _row(24400, "30"), _row(24500, "48")]
    short_row = strikes[1]
    from datetime import date

    fitted = svc._fit_credit_spread_to_budget(
        strikes, short_row, "PE", date(2026, 12, 22), -1, Decimal("2000"), max_wing_pts=Decimal("50")
    )
    # Only wing within 50 pts of 24400 is none (24300 is 100 away) -> no fit.
    assert fitted is None
    fitted_wide = svc._fit_credit_spread_to_budget(
        strikes, short_row, "PE", date(2026, 12, 22), -1, Decimal("2000"), max_wing_pts=Decimal("100")
    )
    assert fitted_wide is not None


# --- Item 7: regime-conditional expectancy ------------------------------------


async def _seed_journal(db_session, *, regime: str, count: int, pnl: str) -> None:
    user = User(
        email=f"s1-{uuid.uuid4().hex[:8]}@example.com",
        username=f"s1{uuid.uuid4().hex[:8]}",
        full_name="S1 Test",
        password_hash="x",
    )
    db_session.add(user)
    await db_session.flush()
    now = utc_now()
    for i in range(count):
        ts = now - timedelta(days=count - i)
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY22DEC2624500CE",
                strategy_code="IRON_CONDOR",
                market_regime=regime,
                outcome_status="WIN" if Decimal(pnl) > 0 else "LOSS",
                net_pnl_inr=Decimal(pnl),
                entry_ts=ts,
                exit_ts=ts + timedelta(minutes=30),
            )
        )
    await db_session.commit()


@pytest.mark.asyncio
async def test_regime_expectancy_falls_back_below_n50(db_session) -> None:
    await _seed_journal(db_session, regime="RANGE_BOUND", count=10, pnl="500.00")
    strategy_stats = StrategyExpectancyStats(
        strategy_code="IRON_CONDOR",
        source="SHADOW_JOURNAL",
        sample_count=80,
        win_rate=Decimal("0.60"),
        avg_win_inr=Decimal("800.00"),
        avg_loss_inr=Decimal("600.00"),
        avg_charges_inr=Decimal("0"),
        avg_slippage_inr=Decimal("0"),
        net_expectancy_inr=Decimal("100.00"),
        backtest_expectancy_inr=None,
    )
    stats = await compute_regime_conditional_expectancy(
        db_session, strategy_code="IRON_CONDOR", market_regime="RANGE_BOUND", strategy_stats=strategy_stats
    )
    assert stats.source == "STRATEGY_LEVEL"
    assert stats.shrunk_expectancy_inr == Decimal("100.00")
    assert stats.cell_sample_count == 10


@pytest.mark.asyncio
async def test_regime_expectancy_shrinks_at_n50(db_session) -> None:
    await _seed_journal(db_session, regime="RANGE_BOUND", count=50, pnl="500.00")
    strategy_stats = StrategyExpectancyStats(
        strategy_code="IRON_CONDOR",
        source="SHADOW_JOURNAL",
        sample_count=80,
        win_rate=Decimal("0.60"),
        avg_win_inr=Decimal("800.00"),
        avg_loss_inr=Decimal("600.00"),
        avg_charges_inr=Decimal("0"),
        avg_slippage_inr=Decimal("0"),
        net_expectancy_inr=Decimal("100.00"),
        backtest_expectancy_inr=None,
    )
    stats = await compute_regime_conditional_expectancy(
        db_session, strategy_code="IRON_CONDOR", market_regime="RANGE_BOUND", strategy_stats=strategy_stats
    )
    assert stats.source == "REGIME_SHRUNK"
    # weight = 50/(50+50) = 0.5 -> 0.5*500 + 0.5*100 = 300
    assert stats.shrunk_expectancy_inr == Decimal("300.00")


# --- Item 10: calibration gate wiring -----------------------------------------


def test_calibration_unavailable_without_module() -> None:
    result = evaluate_calibrated_expectancy_gate(
        features={"strategy_code": "IRON_CONDOR"},
        win_inr=Decimal("1000"),
        loss_inr=Decimal("2000"),
        round_trip_cost_inr=Decimal("150"),
        max_loss_inr=Decimal("2000"),
        min_ratio=Decimal("0.15"),
    )
    assert result["calibration_status"] == "UNAVAILABLE"
    assert result["passed"] is True  # model-EV hurdle applies instead


def test_calibration_available_gates_on_calibrated_ev(monkeypatch) -> None:
    pkg = types.ModuleType("app.shadow")
    mod = types.ModuleType("app.shadow.calibration")
    mod.calibrated_probability = lambda features: Decimal("0.80")  # noqa: ARG005
    pkg.calibration = mod
    monkeypatch.setitem(sys.modules, "app.shadow", pkg)
    monkeypatch.setitem(sys.modules, "app.shadow.calibration", mod)
    result = evaluate_calibrated_expectancy_gate(
        features={"strategy_code": "IRON_CONDOR"},
        win_inr=Decimal("1000"),
        loss_inr=Decimal("2000"),
        round_trip_cost_inr=Decimal("150"),
        max_loss_inr=Decimal("2000"),
        min_ratio=Decimal("0.15"),
    )
    assert result["calibration_status"] == "AVAILABLE"
    # M5: p is net-of-cost, so costs are not subtracted twice:
    # EV = 0.8*1000 - 0.2*2000 = 400 >= 0.15*2000=300 -> pass
    assert result["calibrated_ev_inr"] == Decimal("400.00")
    assert result["passed"] is True


# --- Item 8: paper broker SL gap simulation -----------------------------------


def test_broker_sl_fill_gap_through_buy() -> None:
    fill = simulate_broker_sl_fill(
        side="BUY",
        stop_price=Decimal("80"),
        bid_price=Decimal("55"),
        ask_price=Decimal("57"),
        ltp=Decimal("56"),
    )
    assert fill < Decimal("80")  # fills at gapped bid, not the stop
    assert fill <= Decimal("55")


def test_broker_sl_fill_gap_through_sell() -> None:
    fill = simulate_broker_sl_fill(
        side="SELL",
        stop_price=Decimal("120"),
        bid_price=Decimal("143"),
        ask_price=Decimal("145"),
        ltp=Decimal("144"),
    )
    assert fill > Decimal("120")
    assert fill >= Decimal("145")


def test_broker_sl_fill_no_gap_fills_near_stop() -> None:
    fill = simulate_broker_sl_fill(
        side="BUY",
        stop_price=Decimal("80"),
        bid_price=Decimal("79.5"),
        ask_price=Decimal("80.5"),
        ltp=Decimal("80"),
    )
    assert fill <= Decimal("80")
    assert fill > Decimal("78")


# --- Item 9: condor adjustment -------------------------------------------------


def _condor_legs_meta(tested_delta: str = "0.30") -> list[dict]:
    return [
        {
            "side": "SELL",
            "option_type": "CE",
            "strike_price": Decimal("24650"),
            "entry_price": Decimal("30"),
            "current_price": Decimal("55"),
            "quantity": 65,
            "delta": Decimal(tested_delta),
        },
        {
            "side": "BUY",
            "option_type": "CE",
            "strike_price": Decimal("24800"),
            "entry_price": Decimal("11"),
            "current_price": Decimal("22"),
            "quantity": 65,
        },
        {
            "side": "SELL",
            "option_type": "PE",
            "strike_price": Decimal("24350"),
            "entry_price": Decimal("32"),
            "current_price": Decimal("10"),
            "quantity": 65,
            "delta": Decimal("0.08"),
        },
        {
            "side": "BUY",
            "option_type": "PE",
            "strike_price": Decimal("24200"),
            "entry_price": Decimal("12"),
            "current_price": Decimal("4"),
            "quantity": 65,
        },
    ]


def _roll_candidate() -> dict:
    return {
        "new_short_strike": Decimal("24400"),
        "new_short_premium": Decimal("24"),
        "new_long_strike": Decimal("24250"),
        "new_long_premium": Decimal("7"),
    }


def test_adjustment_triggers_and_rolls() -> None:
    decision = evaluate_condor_adjustment(
        legs_meta=_condor_legs_meta("0.30"),
        spot_price=Decimal("24600"),
        original_credit_inr=Decimal("2535"),  # (30+32-11-12)*65
        original_max_loss_inr=Decimal("7215"),  # 150*65 - 2535
        roll_candidate=_roll_candidate(),
    )
    assert decision.should_roll is True
    assert decision.tested_side == "CE"
    assert decision.untested_side == "PE"
    assert decision.roll_credit_inr is not None and decision.roll_credit_inr > 0


def test_adjustment_no_trigger_below_delta() -> None:
    decision = evaluate_condor_adjustment(
        legs_meta=_condor_legs_meta("0.15"),
        spot_price=Decimal("24550"),
        original_credit_inr=Decimal("2535"),
        original_max_loss_inr=Decimal("7215"),
        roll_candidate=_roll_candidate(),
    )
    assert decision.should_roll is False
    assert decision.reason == "TESTED_DELTA_BELOW_TRIGGER"


def test_adjustment_max_loss_guard() -> None:
    candidate = {
        "new_short_strike": Decimal("24450"),
        "new_short_premium": Decimal("30"),
        "new_long_strike": Decimal("24200"),
        "new_long_premium": Decimal("9"),
    }  # 250-wide untested wing -> post-roll max loss exceeds original
    decision = evaluate_condor_adjustment(
        legs_meta=_condor_legs_meta("0.30"),
        spot_price=Decimal("24600"),
        original_credit_inr=Decimal("2535"),
        original_max_loss_inr=Decimal("7215"),
        roll_candidate=candidate,
    )
    assert decision.should_roll is False
    assert decision.reason == "POST_ROLL_MAX_LOSS_EXCEEDS_ORIGINAL"


def test_adjustment_only_one_roll() -> None:
    decision = evaluate_condor_adjustment(
        legs_meta=_condor_legs_meta("0.30"),
        spot_price=Decimal("24600"),
        original_credit_inr=Decimal("2535"),
        original_max_loss_inr=Decimal("7215"),
        roll_candidate=_roll_candidate(),
        already_rolled=True,
    )
    assert decision.should_roll is False
    assert decision.reason == "ALREADY_ROLLED_ONCE"


# --- Item 8: broker-side SL placement with mock broker -------------------------


class _CapturingBroker:
    def __init__(self) -> None:
        self.requests: list = []

    async def place_order(self, order):  # noqa: ANN001, ANN202
        from app.brokers.base import BrokerOrderResult

        self.requests.append(order)
        return BrokerOrderResult(accepted=True, broker_order_id="MOCK-SL-1", status="OPEN", message="ok")


async def _seed_open_position(db_session):  # noqa: ANN001, ANN202
    from app.models.trading import BrokerOrder, Position

    user = User(
        email=f"s1sl-{uuid.uuid4().hex[:8]}@example.com",
        username=f"s1sl{uuid.uuid4().hex[:8]}",
        full_name="S1 SL Test",
        password_hash="x",
    )
    db_session.add(user)
    await db_session.flush()
    pos = Position(
        user_id=user.id,
        trading_symbol="NIFTY22DEC2624500CE",
        symbol_token="12345",
        underlying_name="NIFTY",
        strategy_code="LONG_CALL_MOMENTUM",
        exchange="NFO",
        product_type="INTRADAY",
        holding_mode="INTRADAY",
        side="BUY",
        quantity=65,
        average_entry_price=Decimal("120"),
        current_price=Decimal("118"),
        stop_loss_price=Decimal("90"),
        target_price=Decimal("180"),
        status="OPEN",
    )
    db_session.add(pos)
    await db_session.flush()
    order = BrokerOrder(
        user_id=user.id,
        idempotency_key=f"entry-{pos.id}",
        broker_name="mock",
        order_purpose="ENTRY",
        order_tag="ENTRY-TEST",
        exchange="NFO",
        trading_symbol=pos.trading_symbol,
        symbol_token=pos.symbol_token,
        side="BUY",
        order_type="LIMIT",
        product_type="INTRADAY",
        quantity=65,
        filled_quantity=65,
        status="COMPLETE",
    )
    db_session.add(order)
    await db_session.commit()
    return user, pos, order


@pytest.mark.asyncio
async def test_broker_sl_defaults_to_stoploss_limit(db_session) -> None:
    from app.execution.reconciler import _place_broker_stop_loss

    user, pos, order = await _seed_open_position(db_session)
    broker = _CapturingBroker()
    sl_id = await _place_broker_stop_loss(db_session, broker=broker, user_id=user.id, order=order, pos=pos)
    assert sl_id is not None
    assert len(broker.requests) == 1
    req = broker.requests[0]
    assert req.order_type == "STOPLOSS_LIMIT"
    assert req.side == "SELL"
    assert req.trigger_price == Decimal("90.00")
    assert req.price == Decimal("88.20")  # 2% buffer below trigger


@pytest.mark.asyncio
async def test_broker_sl_market_when_configured(db_session, monkeypatch) -> None:
    from app.core.config import get_settings
    from app.execution.reconciler import _place_broker_stop_loss

    monkeypatch.setenv("BROKER_SL_ORDER_TYPE", "STOPLOSS_MARKET")
    get_settings.cache_clear()
    try:
        user, pos, order = await _seed_open_position(db_session)
        broker = _CapturingBroker()
        sl_id = await _place_broker_stop_loss(db_session, broker=broker, user_id=user.id, order=order, pos=pos)
        assert sl_id is not None
        req = broker.requests[0]
        assert req.order_type == "STOPLOSS_MARKET"
        assert req.price == Decimal("0.00")
        assert req.trigger_price == Decimal("90.00")
    finally:
        get_settings.cache_clear()


# --- Item 1: gating EV is risk-neutral (no physical drift) --------------------


def test_surface_ev_risk_neutral_without_drift() -> None:
    from app.analytics.payoff import compute_surface_implied_pop_and_ev

    legs = [_leg("CE", "BUY", "24500", "120")]
    neutral = compute_surface_implied_pop_and_ev(
        legs=legs,
        spot_price=SPOT,
        t_expiry_years=0.02,
        fallback_iv_pct=14.0,
        physical_drift_annual=None,
    )
    at_rate = compute_surface_implied_pop_and_ev(
        legs=legs,
        spot_price=SPOT,
        t_expiry_years=0.02,
        fallback_iv_pct=14.0,
        physical_drift_annual=0.068,
    )
    bullish_drift = compute_surface_implied_pop_and_ev(
        legs=legs,
        spot_price=SPOT,
        t_expiry_years=0.02,
        fallback_iv_pct=14.0,
        physical_drift_annual=2.0,
    )
    assert neutral.managed_ev_inr == at_rate.managed_ev_inr
    assert bullish_drift.managed_ev_inr > neutral.managed_ev_inr
