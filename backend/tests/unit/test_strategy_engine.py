from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.strategies.base import StrategyLegBlueprint
from app.strategies.registry import STRATEGY_BY_CODE, STRATEGY_CATALOG
from app.strategies.scoring import score_strategy_candidate


def test_all_registered_strategies_are_defined_risk() -> None:
    assert len(STRATEGY_CATALOG) >= 27
    codes = {spec.strategy_code for spec in STRATEGY_CATALOG}
    assert {
        "BROKEN_WING_BUTTERFLY",
        "SKEWED_IV_CREDIT_SPREAD",
        "MEAN_REVERSION_VWAP_CONDOR",
    } <= codes
    for spec in STRATEGY_CATALOG:
        assert spec.is_defined_risk is True
        assert len(spec.invalidation_rules) >= 1
        assert spec.max_holding_minutes > 0


def test_quant_edge_accuracy_vetoes_and_hedge_upgrade() -> None:
    from app.strategies.scoring import QuantEdgeContext

    spec_single = STRATEGY_BY_CODE["LONG_CALL_MOMENTUM"]
    liquid_leg = StrategyLegBlueprint(
        token="50001",
        trading_symbol="NIFTY03DEC2624500CE",
        option_type="CE",
        side="BUY",
        strike_price=Decimal("24500"),
        expiry_date=date(2026, 12, 3),
        lot_size=75,
        lots=1,
        entry_price=Decimal("140.00"),
        bid_price=Decimal("139.75"),
        ask_price=Decimal("140.25"),
        liquidity_score=Decimal("88.00"),
    )
    choppy_ctx = QuantEdgeContext(
        spot_price=Decimal("24500"),
        vwap_cross_count_12=4,
        choppiness_index=Decimal("64.5"),
        adx_14=Decimal("18.0"),
        remaining_expected_move_pts=Decimal("60"),
        breakeven_distance_pts=Decimal("95"),
        estimated_slippage_inr=Decimal("900"),
        expected_value_inr=Decimal("700"),
        rolling_oi_conflict=True,
        hedge_upgrade_recommended=True,
        hedge_upgrade_reason="HIGH_IVP_OR_VIX",
    )
    vetoed = score_strategy_candidate(
        spec=spec_single,
        market_regime="BULLISH_TREND",
        legs=[liquid_leg],
        reward_to_risk=Decimal("1.60"),
        atm_iv_pct=Decimal("21.0"),
        hv_20_pct=Decimal("16.0"),
        quant_context=choppy_ctx,
    )
    assert vetoed.status == "WAIT"
    veto_list = vetoed.breakdown.get("veto_reasons") or []
    for flag in (
        "CHOPPY_VWAP_WHIP",
        "BREAKEVEN_EXCEEDS_REMAINING_MOVE",
        "SPREAD_SLIPPAGE_ERODES_EV",
        "ROLLING_OI_TRAP_CONFLICT",
    ):
        assert flag in veto_list
    assert vetoed.breakdown["hedge_upgrade_recommended"] is True


def test_scoring_returns_wait_on_illiquid_or_incompatible_regime() -> None:
    spec = STRATEGY_BY_CODE["BULL_CALL_SPREAD"]
    illiquid_leg = StrategyLegBlueprint(
        token="50001",
        trading_symbol="NIFTY03DEC2624500CE",
        option_type="CE",
        side="BUY",
        strike_price=Decimal("24500"),
        expiry_date=date(2026, 12, 3),
        lot_size=75,
        lots=1,
        entry_price=Decimal("140.00"),
        bid_price=Decimal("135.00"),
        ask_price=Decimal("145.00"),
        liquidity_score=Decimal("20.00"),
    )

    # Incompatible regime + poor liquidity must return WAIT
    res_wait = score_strategy_candidate(
        spec=spec,
        market_regime="BEARISH_TREND",
        legs=[illiquid_leg],
        reward_to_risk=Decimal("1.50"),
        atm_iv_pct=Decimal("15.0"),
        hv_20_pct=Decimal("14.0"),
    )
    assert res_wait.status == "WAIT"

    liquid_leg = StrategyLegBlueprint(
        token="50001",
        trading_symbol="NIFTY03DEC2624500CE",
        option_type="CE",
        side="BUY",
        strike_price=Decimal("24500"),
        expiry_date=date(2026, 12, 3),
        lot_size=75,
        lots=1,
        entry_price=Decimal("140.00"),
        bid_price=Decimal("139.75"),
        ask_price=Decimal("140.25"),
        liquidity_score=Decimal("88.00"),
    )
    res_ok = score_strategy_candidate(
        spec=spec,
        market_regime="BULLISH_TREND",
        legs=[liquid_leg],
        reward_to_risk=Decimal("1.80"),
        atm_iv_pct=Decimal("15.0"),
        hv_20_pct=Decimal("14.0"),
        historical_expectancy_inr=Decimal("320.00"),
        historical_profit_factor=Decimal("1.65"),
    )
    assert res_ok.status == "CANDIDATE"
    assert res_ok.total_score > Decimal("75.00")
    assert res_ok.breakdown["historical_source"] == "OUT_OF_SAMPLE_METRICS"
