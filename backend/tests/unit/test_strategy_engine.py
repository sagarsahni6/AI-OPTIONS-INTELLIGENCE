from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.strategies.base import StrategyLegBlueprint
from app.strategies.registry import STRATEGY_BY_CODE, STRATEGY_CATALOG
from app.strategies.scoring import score_strategy_candidate


def test_all_registered_strategies_are_defined_risk() -> None:
    assert len(STRATEGY_CATALOG) >= 9
    for spec in STRATEGY_CATALOG:
        assert spec.is_defined_risk is True
        assert len(spec.invalidation_rules) >= 1
        assert spec.max_holding_minutes > 0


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
