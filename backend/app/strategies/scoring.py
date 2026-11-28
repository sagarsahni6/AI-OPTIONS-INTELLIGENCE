from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.strategies.base import StrategyLegBlueprint, StrategySpec


@dataclass(slots=True)
class StrategyScoreResult:
    total_score: Decimal  # 0..100
    status: str  # CANDIDATE or WAIT
    breakdown: dict[str, Any]


def score_strategy_candidate(
    *,
    spec: StrategySpec,
    market_regime: str,
    legs: list[StrategyLegBlueprint],
    reward_to_risk: Decimal,
    atm_iv_pct: Decimal | None,
    hv_20_pct: Decimal | None,
    historical_expectancy_inr: Decimal | None = None,
    historical_profit_factor: Decimal | None = None,
) -> StrategyScoreResult:
    """Documented multi-factor scoring formula (never optimizes solely for win rate).

    Components (100 points max):
      1. Regime compatibility: 0..25
      2. Contract liquidity & spread cost: 0..20
      3. Reward-to-risk ratio: 0..20
      4. Volatility regime fit: 0..15
      5. Out-of-sample expectancy & profit factor: 0..20 (neutral 10.0 baseline if unbacktested)
    """
    # 1. Regime fit (25 pts)
    regime_pts = 25.0 if market_regime in spec.eligible_regimes else 5.0

    # 2. Liquidity & spread cost (20 pts)
    if legs:
        min_liq = min(float(leg.liquidity_score) for leg in legs)
        liq_pts = min(20.0, max(0.0, (min_liq / 100.0) * 20.0))
    else:
        min_liq = 0.0
        liq_pts = 0.0

    # 3. Reward-to-risk (20 pts)
    rr_val = float(reward_to_risk)
    if spec.category == "DEFINED_RISK_SELLING":
        # Credit spreads typically range 0.25..1.0 R:R
        rr_pts = min(20.0, max(0.0, (rr_val / 0.8) * 20.0))
    else:
        rr_pts = min(20.0, max(0.0, (rr_val / 2.5) * 20.0))

    # 4. Volatility fit (15 pts)
    vol_pts = 10.0
    if atm_iv_pct is not None and hv_20_pct is not None:
        iv_diff = float(atm_iv_pct - hv_20_pct)
        if spec.category == "DEFINED_RISK_SELLING":
            vol_pts = 15.0 if iv_diff >= 0 else 8.0
        else:
            vol_pts = 15.0 if iv_diff <= 4.0 else 7.0

    # 5. Historical expectancy & profit factor (20 pts)
    if historical_expectancy_inr is not None and historical_profit_factor is not None:
        pf = float(historical_profit_factor)
        exp = float(historical_expectancy_inr)
        hist_pts = 0.0
        if exp > 0 and pf >= 1.2:
            hist_pts = min(20.0, 10.0 + (pf - 1.2) * 10.0)
        elif exp > 0:
            hist_pts = 8.0
        hist_note = "OUT_OF_SAMPLE_METRICS"
    else:
        hist_pts = 10.0
        hist_note = "NO_BACKTEST_NEUTRAL_BASELINE"

    total = Decimal(str(round(regime_pts + liq_pts + rr_pts + vol_pts + hist_pts, 2)))
    meets_evidence = (
        market_regime in spec.eligible_regimes
        and min_liq >= float(spec.min_liquidity_score)
        and reward_to_risk >= spec.min_reward_to_risk
        and total >= Decimal("55.00")
    )

    return StrategyScoreResult(
        total_score=total,
        status="CANDIDATE" if meets_evidence else "WAIT",
        breakdown={
            "formula_version": "v1.0.0",
            "regime_compatibility_pts": round(regime_pts, 2),
            "liquidity_spread_pts": round(liq_pts, 2),
            "reward_to_risk_pts": round(rr_pts, 2),
            "volatility_fit_pts": round(vol_pts, 2),
            "historical_expectancy_pts": round(hist_pts, 2),
            "historical_source": hist_note,
            "min_leg_liquidity_score": round(min_liq, 2),
        },
    )
