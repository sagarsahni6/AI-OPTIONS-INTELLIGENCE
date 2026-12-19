from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.strategies.base import StrategyLegBlueprint, StrategySpec


@dataclass(slots=True)
class QuantEdgeContext:
    """Option-chain microstructure and technical structure inputs for institutional scoring."""

    spot_price: Decimal | None = None
    total_net_gex: Decimal | None = None
    gamma_flip_strike: Decimal | None = None
    max_pain_strike: Decimal | None = None
    oi_resistance_strike: Decimal | None = None
    oi_support_strike: Decimal | None = None
    pcr_oi: Decimal | None = None
    iv_skew_25d: Decimal | None = None
    iv_term_spread: Decimal | None = None
    net_call_oi_change: int | None = None
    net_put_oi_change: int | None = None
    dominant_positioning: str | None = None
    iv_percentile: Decimal | None = None
    iv_history_status: str | None = None
    parkinson_hv_pct: Decimal | None = None
    adx_14: Decimal | None = None
    supertrend_direction: str | None = None
    vwap: Decimal | None = None
    cpr: dict[str, Any] = field(default_factory=dict)
    volume_profile: dict[str, Any] = field(default_factory=dict)
    orb_status: str | None = None
    vix_level: Decimal | None = None
    vix_change_pct: Decimal | None = None
    vix_provenance: str | None = None
    constituent_breadth_score: float | None = None
    breadth_provenance: str | None = None
    expiry_dte_days: int | None = None
    learning_calibration_pts: float = 0.0
    expected_value_inr: Decimal | None = None
    prob_of_profit_pct: Decimal | None = None
    risk_budget_inr: Decimal | None = None
    macd_histogram: Decimal | None = None
    vwap_upper_1sd: Decimal | None = None
    vwap_lower_1sd: Decimal | None = None
    fii_net_bias: str | None = None
    # Continuous 5-session cumulative cash-flow score in [-1, 1] (E3).
    # Preferred over the binary bias vote when available.
    fii_flow_score: float | None = None
    # FII futures positioning bucket (E1) — shadow-measured conditioner,
    # deliberately carries no scoring weight until ledger evidence exists.
    fii_positioning_bucket: str | None = None
    fii_age_trading_days: int | None = None
    # Intraday institutional proxies (E5) — shadow tags only, no weight yet.
    intraday_oi_buildup: str | None = None
    futures_basis_pts: float | None = None
    gamma_blast_accelerators: int = 0
    gamma_blast_active: bool = False
    gamma_blast_structure: str | None = None
    gamma_blast_has_short_covering: bool = False
    gamma_blast_confirmation_pts: float = 0.0
    entry_rule_failures: list[str] = field(default_factory=list)
    quarantined: bool = False
    quarantine_reason: str | None = None
    vwap_cross_count_12: int = 0
    choppiness_index: Decimal | None = None
    remaining_expected_move_pts: Decimal | None = None
    breakeven_distance_pts: Decimal | None = None
    estimated_slippage_inr: Decimal | None = None
    rolling_oi_conflict: bool = False
    hedge_upgrade_recommended: bool = False
    hedge_upgrade_reason: str | None = None
    is_chop_regime: bool = False
    ml_win_prob_pct: float | None = None
    ml_quality_delta: float = 0.0
    ml_model_active: bool = False
    ml_top_drivers: list[dict[str, Any]] = field(default_factory=list)
    ml_min_win_prob_pct: float = 42.0
    max_loss_per_lot_inr: Decimal | None = None
    min_expectancy_ratio: Decimal = Decimal("0.15")
    phase4_blockers: list[str] = field(default_factory=list)
    round_trip_cost_inr: Decimal | None = None
    target_profit_inr: Decimal | None = None
    cost_coverage_ratio: Decimal | None = None
    cost_coverage_max_ratio: Decimal = Decimal("0.15")
    calibration_status: str = "UNAVAILABLE"
    calibrated_probability: float | None = None
    calibrated_ev_inr: Decimal | None = None
    trend_edge_k: float | None = None
    trend_conditional_drift_annual: float | None = None
    # True max loss (hurdle denominator, C3) is max_loss_per_lot_inr above.
    # Managed/stop risk is reported separately and never dilutes the hurdle.
    managed_risk_per_lot_inr: Decimal | None = None
    stop_risk_per_lot_inr: Decimal | None = None
    premium_at_risk_per_lot_inr: Decimal | None = None
    # Capital feasibility (M10): CANDIDATE requires >=1 sizeable lot within
    # exposure limits; unknown (legacy callers) does not block.
    sizing_lots: int | None = None
    exposure_ok: bool | None = None


@dataclass(slots=True)
class StrategyScoreResult:
    total_score: Decimal  # 0..100
    status: str  # CANDIDATE or WAIT
    breakdown: dict[str, Any]


def _evaluate_gex_and_wall_edge(
    *,
    spec: StrategySpec,
    direction: str,
    legs: list[StrategyLegBlueprint],
    ctx: QuantEdgeContext,
) -> tuple[float, str, list[str]]:
    vetoes: list[str] = []
    if ctx.total_net_gex is None:
        return 0.0, "UNKNOWN", vetoes

    net_gex = float(ctx.total_net_gex)
    gex_regime = "NEGATIVE_GEX" if net_gex < 0 else ("POSITIVE_GEX" if net_gex > 0 else "NEUTRAL")
    spot = float(ctx.spot_price) if ctx.spot_price else 0.0
    adx = float(ctx.adx_14) if ctx.adx_14 is not None else 18.0
    pts = 0.0

    is_seller = spec.category == "DEFINED_RISK_SELLING"
    is_long_vol = spec.strategy_code == "LOW_IV_BB_SQUEEZE_STRADDLE"

    if is_seller:
        if net_gex > 0 and adx < 25.0:
            pts += 4.0
        elif net_gex < 0:
            pts -= 4.0
            if spec.strategy_code in {"IRON_BUTTERFLY", "MAX_PAIN_IRON_FLY"} and adx >= 26.0:
                vetoes.append("SHORT_GAMMA_FLY_IN_NEGATIVE_GEX_TREND")
    elif is_long_vol:
        pts += 4.0 if net_gex < 0 else -3.0
    else:
        if net_gex < 0:
            pts += 4.0
        elif net_gex > 0 and spec.trading_style == "SCALPING" and adx < 20.0:
            pts -= 3.5

        if ctx.gamma_flip_strike is not None and spot > 0:
            flip = float(ctx.gamma_flip_strike)
            if (direction == "BULLISH" and spot > flip and net_gex < 0) or (
                direction == "BEARISH" and spot < flip and net_gex < 0
            ):
                pts += 2.0

        # Check OI wall clearance on single-leg buys
        if len(legs) == 1 and spot > 0:
            pos_label = ctx.dominant_positioning or ""
            if direction == "BULLISH" and ctx.oi_resistance_strike is not None:
                res_k = float(ctx.oi_resistance_strike)
                dist_pct = (res_k - spot) / spot * 100.0
                if spec.strategy_code == "EXPIRY_GAMMA_BLAST" and ctx.gamma_blast_has_short_covering:
                    pts += 2.0
                elif 0.0 <= dist_pct < 0.35 and net_gex > 0 and pos_label == "CALL_WRITING_RESISTANCE":
                    vetoes.append("SPOT_PINNED_UNDER_CALL_WALL")
                elif dist_pct >= 0.75:
                    pts += 1.5
            elif direction == "BEARISH" and ctx.oi_support_strike is not None:
                sup_k = float(ctx.oi_support_strike)
                dist_pct = (spot - sup_k) / spot * 100.0
                if spec.strategy_code == "EXPIRY_GAMMA_BLAST" and ctx.gamma_blast_has_short_covering:
                    pts += 2.0
                elif 0.0 <= dist_pct < 0.35 and net_gex > 0 and pos_label == "PUT_WRITING_SUPPORT":
                    vetoes.append("SPOT_PINNED_ABOVE_PUT_WALL")
                elif dist_pct >= 0.75:
                    pts += 1.5

    return pts, gex_regime, vetoes


def _evaluate_oi_and_pcr_flow(
    *,
    spec: StrategySpec,
    direction: str,
    legs: list[StrategyLegBlueprint],
    mtf_alignment_score: int | None,
    ctx: QuantEdgeContext,
) -> tuple[float, str, list[str]]:
    vetoes: list[str] = []
    pts = 0.0
    pos_label = ctx.dominant_positioning or "UNKNOWN"
    mtf = mtf_alignment_score or 0

    if direction == "BULLISH":
        if pos_label in {"PUT_WRITING_SUPPORT", "LONG_CALL_ACCUMULATION"}:
            pts += 4.0
        elif pos_label == "CALL_WRITING_RESISTANCE":
            pts -= 4.5
            if spec.category in {"BUYING", "SCALPING"} and mtf <= -25:
                vetoes.append("OPPOSING_OI_FLOW_AND_MTF")
    elif direction == "BEARISH":
        if pos_label in {"CALL_WRITING_RESISTANCE", "LONG_PUT_HEDGING"}:
            pts += 4.0
        elif pos_label == "PUT_WRITING_SUPPORT":
            pts -= 4.5
            if spec.category in {"BUYING", "SCALPING"} and mtf >= 25:
                vetoes.append("OPPOSING_OI_FLOW_AND_MTF")
    elif pos_label in {"BALANCED", "PUT_WRITING_SUPPORT", "CALL_WRITING_RESISTANCE"}:
        pts += 1.5

    if ctx.pcr_oi is not None:
        pcr = float(ctx.pcr_oi)
        if spec.category in {"BUYING", "SCALPING"} and len(legs) == 1:
            if direction == "BULLISH" and pcr >= 1.55 and pos_label != "PUT_WRITING_SUPPORT":
                pts -= 4.0
                if mtf < 20:
                    vetoes.append("OVERBOUGHT_PCR_CHASE_RISK")
            elif direction == "BEARISH" and pcr <= 0.50 and pos_label != "CALL_WRITING_RESISTANCE":
                pts -= 4.0
                if mtf > -20:
                    vetoes.append("OVERSOLD_PCR_CHASE_RISK")
        elif spec.category == "DEFINED_RISK_SELLING" and 0.75 <= pcr <= 1.25:
            pts += 2.0

    return pts, pos_label, vetoes


def _evaluate_vrp_edge(
    *,
    spec: StrategySpec,
    legs: list[StrategyLegBlueprint],
    atm_iv_pct: Decimal | None,
    hv_20_pct: Decimal | None,
    ctx: QuantEdgeContext,
) -> tuple[float, Decimal | None, list[str]]:
    vetoes: list[str] = []
    ref_hv = ctx.parkinson_hv_pct or hv_20_pct
    vrp_pct = (
        (atm_iv_pct - ref_hv).quantize(Decimal("0.01"))
        if (atm_iv_pct is not None and ref_hv is not None)
        else None
    )

    use_ivp = ctx.iv_history_status == "VALID" and ctx.iv_percentile is not None
    ivp_val = float(ctx.iv_percentile) if (use_ivp and ctx.iv_percentile is not None) else None
    vrp_f = float(vrp_pct) if vrp_pct is not None else None
    pts = 0.0

    if spec.category == "DEFINED_RISK_SELLING":
        if (ivp_val is not None and ivp_val >= 55.0) or (vrp_f is not None and vrp_f >= 2.0):
            pts += 4.0
        elif vrp_f is not None and vrp_f <= -2.5:
            pts -= 5.0
            vetoes.append("NEGATIVE_VRP_CHEAP_PREMIUM")
        elif ivp_val is not None and ivp_val <= 15.0 and (vrp_f is None or vrp_f < 0.0):
            vetoes.append("LOW_IVP_UNFAVORABLE_CREDIT")
        if ctx.iv_term_spread is not None and float(ctx.iv_term_spread) >= 0.8:
            pts += 1.5
    elif spec.strategy_code == "LOW_IV_BB_SQUEEZE_STRADDLE":
        if (ivp_val is not None and ivp_val <= 35.0) or (vrp_f is not None and vrp_f <= 1.5):
            pts += 4.5
        elif vrp_f is not None and vrp_f >= 6.0:
            vetoes.append("ELEVATED_IV_STRADDLE_CRUSH_RISK")
    else:
        is_naked_option_buy = (
            spec.category in {"BUYING", "SCALPING"}
            and len(legs) == 1
            and legs[0].option_type in {"CE", "PE"}
        )
        adx_val = float(ctx.adx_14) if ctx.adx_14 is not None else 18.0
        if ((ivp_val is not None and ivp_val <= 40.0) or (vrp_f is not None and vrp_f <= 1.5)) and adx_val >= 20.0:
            pts += 3.0
        elif is_naked_option_buy and vrp_f is not None and vrp_f >= 6.5:
            pts -= 6.0
            vetoes.append("EXTREME_IV_CRUSH_RISK")
        elif is_naked_option_buy and ivp_val is not None and ivp_val >= 75.0 and (vrp_f is None or vrp_f >= 3.0):
            pts -= 4.5
            vetoes.append("HIGH_IVP_DEBIT_CRUSH_RISK")

    return pts, vrp_pct, vetoes


def _evaluate_macro_pulse_edge(
    *,
    spec: StrategySpec,
    direction: str,
    legs: list[StrategyLegBlueprint],
    ctx: QuantEdgeContext,
) -> tuple[float, list[str]]:
    pts = 0.0
    vetoes: list[str] = []
    vix_chg = float(ctx.vix_change_pct) if ctx.vix_change_pct is not None else None
    breadth = ctx.constituent_breadth_score
    # Provenance gating (E6): hard vetoes require LIVE quotes. Mock/stale
    # provenance downgrades to points-only so shadow evidence is not
    # polluted by vetoes no live session would have produced. A missing
    # provenance (legacy callers/tests) is treated as LIVE for compat.
    vix_live = (ctx.vix_provenance or "LIVE").upper() == "LIVE"
    breadth_live = (ctx.breadth_provenance or "LIVE").upper() == "LIVE"

    if vix_chg is not None and vix_chg >= 5.0:
        if spec.category == "DEFINED_RISK_SELLING" and spec.strategy_code != "CALENDAR_IV_TERM_SPREAD":
            pts -= 5.0
            if vix_live:
                vetoes.append("VIX_SPIKE_CREDIT_HAZARD")
        elif spec.strategy_code == "LOW_IV_BB_SQUEEZE_STRADDLE":
            pts += 3.0

    if breadth is not None:
        # Breadth is a divergence guard, not confirmation: the index
        # confirming itself earns no points (E3/E6 de-duplication).
        if direction == "BULLISH" and breadth <= -45.0:
            pts -= 4.5
            if breadth_live and spec.category in {"BUYING", "SCALPING"} and len(legs) == 1:
                vetoes.append("OPPOSING_HEAVYWEIGHT_BREADTH")
        elif direction == "BEARISH" and breadth >= 45.0:
            pts -= 4.5
            if breadth_live and spec.category in {"BUYING", "SCALPING"} and len(legs) == 1:
                vetoes.append("OPPOSING_HEAVYWEIGHT_BREADTH")

    if spec.strategy_code == "EXPIRY_ZERO_DTE_DECAY" and ctx.expiry_dte_days is not None and ctx.expiry_dte_days > 0:
        vetoes.append("REQUIRES_ZERO_DTE_EXPIRY")

    # Anti-chop VWAP whip & Choppiness guard: block directional buys/scalps, reward mean-reversion condors
    adx_val = float(ctx.adx_14) if ctx.adx_14 is not None else 18.0
    chop_val = float(ctx.choppiness_index) if ctx.choppiness_index is not None else 50.0
    is_whip_chop = (ctx.vwap_cross_count_12 >= 3 and adx_val < 24.0) or (chop_val >= 61.8 and adx_val < 22.0)
    if spec.category in {"BUYING", "SCALPING"} and spec.strategy_code != "LOW_IV_BB_SQUEEZE_STRADDLE" and is_whip_chop:
        pts -= 6.0
        vetoes.append("CHOPPY_VWAP_WHIP")
    elif spec.strategy_code == "MEAN_REVERSION_VWAP_CONDOR" and (is_whip_chop or ctx.is_chop_regime):
        pts += 4.0

    # Trap Breakout Divergence: spot breakout without OI/breadth/volume alignment
    if spec.category in {"BUYING", "SCALPING"} and len(legs) == 1:
        pos_label = ctx.dominant_positioning or ""
        if (
            direction == "BULLISH"
            and pos_label == "CALL_WRITING_RESISTANCE"
            and breadth is not None
            and breadth < -15.0
        ) or (
            direction == "BEARISH"
            and pos_label == "PUT_WRITING_SUPPORT"
            and breadth is not None
            and breadth > 15.0
        ):
            pts -= 5.0
            if breadth_live:
                vetoes.append("TRAP_BREAKOUT_DIVERGENCE")
        if ctx.rolling_oi_conflict:
            pts -= 3.5
            vetoes.append("ROLLING_OI_TRAP_CONFLICT")

    # Remaining-session Expected Move vs Breakeven reality check for intraday debit trades
    if (
        spec.trading_style in {"INTRADAY", "SCALPING"}
        and spec.category in {"BUYING", "SCALPING"}
        and ctx.remaining_expected_move_pts is not None
        and ctx.breakeven_distance_pts is not None
        and float(ctx.remaining_expected_move_pts) > 0.0
    ):
        rem_em = float(ctx.remaining_expected_move_pts)
        be_dist = float(ctx.breakeven_distance_pts)
        if be_dist > rem_em * 1.15:
            pts -= 5.5
            vetoes.append("BREAKEVEN_EXCEEDS_REMAINING_MOVE")
        elif be_dist <= rem_em * 0.65:
            pts += 2.0

    # Auto-prefer hedged debit vertical spread when IV is elevated or opposing OI wall is close
    if ctx.hedge_upgrade_recommended:
        if len(legs) == 1 and spec.strategy_code in {"LONG_CALL_MOMENTUM", "LONG_PUT_MOMENTUM", "VWAP_CPR_PULLBACK"}:
            pts -= 6.0
        elif spec.strategy_code in {"BULL_CALL_SPREAD", "BEAR_PUT_SPREAD"}:
            pts += 4.5

    # Broken Wing Butterfly bleed guard: require real directional trend (ADX >= 22) and non-chop regime
    if spec.strategy_code == "BROKEN_WING_BUTTERFLY":
        if is_whip_chop or ctx.is_chop_regime or adx_val < 22.0:
            pts -= 6.5
            vetoes.append("BWB_REQUIRES_TREND_AND_NO_CHOP")

    return pts, vetoes


def _evaluate_structure_fit(
    *,
    spec: StrategySpec,
    direction: str,
    ctx: QuantEdgeContext,
) -> float:
    pts = 0.0
    spot = float(ctx.spot_price) if ctx.spot_price else 0.0
    cpr = ctx.cpr or {}
    vp = ctx.volume_profile or {}

    try:
        cpr_w = float(cpr["cpr_width_pct"]) if cpr.get("cpr_width_pct") is not None else None
    except (TypeError, ValueError):
        cpr_w = None

    if cpr_w is not None:
        if cpr_w <= 0.35 and spec.category in {"BUYING", "SCALPING"}:
            pts += 2.0
        elif cpr_w >= 0.50 and spec.category == "DEFINED_RISK_SELLING":
            pts += 2.0

    if spec.strategy_code == "VWAP_CPR_PULLBACK" and spot > 0 and ctx.vwap is not None:
        vwap_dist_pct = abs(spot - float(ctx.vwap)) / spot * 100.0
        if vwap_dist_pct <= 0.45:
            pts += 3.5

    # Max-pain proximity carries no scoring points: its intraday predictive
    # value is contested, so it is recorded as a shadow tag (intel_tags) and
    # measured in the ledger before it may ever earn weight again.

    if direction == "BULLISH" and ctx.supertrend_direction == "BULLISH" and vp.get("price_position") != "BELOW_VA":
        pts += 1.0
    elif direction == "BEARISH" and ctx.supertrend_direction == "BEARISH" and vp.get("price_position") != "ABOVE_VA":
        pts += 1.0

    # VWAP +/- 1SD stretch guard & MACD momentum confirmation
    if spot > 0 and spec.category in {"BUYING", "SCALPING"}:
        if direction == "BULLISH" and ctx.vwap_upper_1sd is not None:
            u1 = float(ctx.vwap_upper_1sd)
            if spot > u1 * 1.002:
                pts -= 3.5
        elif direction == "BEARISH" and ctx.vwap_lower_1sd is not None:
            l1 = float(ctx.vwap_lower_1sd)
            if spot < l1 * 0.998:
                pts -= 3.5

    if ctx.macd_histogram is not None and direction in {"BULLISH", "BEARISH"}:
        mh = float(ctx.macd_histogram)
        if (direction == "BULLISH" and mh > 0) or (direction == "BEARISH" and mh < 0):
            pts += 1.5
        elif (direction == "BULLISH" and mh < 0) or (direction == "BEARISH" and mh > 0):
            pts -= 2.0

    # FII/DII flow votes exactly once, here in deterministic scoring, on a
    # continuous 5-session scale capped at ±1.5 pts (E3). The binary bias
    # remains a fallback for callers without flow history.
    if direction in {"BULLISH", "BEARISH"}:
        dir_sign = 1.0 if direction == "BULLISH" else -1.0
        if ctx.fii_flow_score is not None:
            pts += 1.5 * max(-1.0, min(1.0, ctx.fii_flow_score)) * dir_sign
        elif ctx.fii_net_bias in {"BULLISH", "BEARISH"}:
            pts += 1.5 if ctx.fii_net_bias == direction else -1.5

    if spec.strategy_code == "EXPIRY_GAMMA_BLAST":
        if "ENTRY_MAX_DTE_2" in ctx.entry_rule_failures:
            pts -= 18.0
        elif ctx.gamma_blast_accelerators >= 3:
            pts += 5.5 + ctx.gamma_blast_confirmation_pts
        elif ctx.gamma_blast_accelerators == 2:
            pts += 3.0 + ctx.gamma_blast_confirmation_pts
        elif ctx.gamma_blast_accelerators < 2:
            pts -= 4.0

    return pts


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
    mtf_alignment_score: int | None = None,
    order_flow_ratio: float | None = None,
    direction: str = "NEUTRAL",
    quant_context: QuantEdgeContext | None = None,
) -> StrategyScoreResult:
    """Institutional multi-factor edge & veto scorer (0..100).

    Components:
      1. Regime compatibility: 0..25
      2. Contract liquidity & spread cost: 0..20
      3. Reward-to-risk ratio: 0..20
      4. Volatility regime fit: 0..15
      5. Out-of-sample expectancy & profit factor: 0..20 (neutral 10.0 baseline if unbacktested)
      6. MTF, Order Flow, GEX/Gamma-Flip, ΔOI Flow, VRP, & Structure Edge: -15..+18 + Hard Vetoes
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
        rr_pts = min(20.0, max(0.0, (rr_val / 0.8) * 20.0))
    else:
        rr_pts = min(20.0, max(0.0, (rr_val / 2.5) * 20.0))

    # 4. Volatility fit (15 pts)
    vol_pts = 10.0
    if atm_iv_pct is not None and hv_20_pct is not None:
        iv_diff = float(atm_iv_pct - hv_20_pct)
        if spec.category == "DEFINED_RISK_SELLING":
            vol_pts = 15.0 if iv_diff >= 1.5 else (11.0 if iv_diff >= 0.0 else 5.0)
        else:
            adx_for_vol = float(quant_context.adx_14) if (quant_context and quant_context.adx_14 is not None) else 20.0
            if -3.0 <= iv_diff <= 2.0 and adx_for_vol >= 20.0:
                vol_pts = 15.0
            elif iv_diff <= 3.5:
                vol_pts = 11.0
            else:
                vol_pts = 5.0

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

    # 6. MTF & Order Flow
    confluence_bonus = 0.0
    if mtf_alignment_score is not None:
        if (direction == "BULLISH" and mtf_alignment_score >= 25) or (
            direction == "BEARISH" and mtf_alignment_score <= -25
        ):
            confluence_bonus += 3.0
        elif direction == "NEUTRAL" and abs(mtf_alignment_score) < 25:
            confluence_bonus += 2.0
        elif (direction == "BULLISH" and mtf_alignment_score <= -25) or (
            direction == "BEARISH" and mtf_alignment_score >= 25
        ):
            confluence_bonus -= 4.0
    if order_flow_ratio is not None:
        if (direction == "BULLISH" and order_flow_ratio >= 0.12) or (
            direction == "BEARISH" and order_flow_ratio <= -0.12
        ):
            confluence_bonus += 2.0

    # 7. Institutional Quant Context (GEX, ΔOI Flow, VRP, Structure)
    quant_edge_pts = 0.0
    gex_regime = "UNKNOWN"
    oi_flow_bias = "UNKNOWN"
    vrp_pct: Decimal | None = (
        (atm_iv_pct - hv_20_pct).quantize(Decimal("0.01"))
        if (atm_iv_pct is not None and hv_20_pct is not None)
        else None
    )
    veto_reasons: list[str] = []

    if quant_context is not None:
        gex_pts, gex_regime, gex_vetoes = _evaluate_gex_and_wall_edge(
            spec=spec, direction=direction, legs=legs, ctx=quant_context
        )
        oi_pts, oi_flow_bias, oi_vetoes = _evaluate_oi_and_pcr_flow(
            spec=spec,
            direction=direction,
            legs=legs,
            mtf_alignment_score=mtf_alignment_score,
            ctx=quant_context,
        )
        vrp_pts, vrp_pct, vrp_vetoes = _evaluate_vrp_edge(
            spec=spec,
            legs=legs,
            atm_iv_pct=atm_iv_pct,
            hv_20_pct=hv_20_pct,
            ctx=quant_context,
        )
        macro_pts, macro_vetoes = _evaluate_macro_pulse_edge(
            spec=spec,
            direction=direction,
            legs=legs,
            ctx=quant_context,
        )
        struct_pts = _evaluate_structure_fit(spec=spec, direction=direction, ctx=quant_context)
        ev_pts = 0.0
        ev_vetoes: list[str] = []
        if quant_context.expected_value_inr is None and historical_expectancy_inr is None:
            # No honest expectancy estimate from any source (model EV missing
            # and no measured historical expectancy): veto rather than
            # substituting a neutral default.
            ev_pts -= 6.0
            ev_vetoes.append("EXPECTANCY_UNAVAILABLE")
        if (
            quant_context.cost_coverage_ratio is not None
            and quant_context.cost_coverage_ratio > quant_context.cost_coverage_max_ratio
        ):
            ev_pts -= 4.0
            ev_vetoes.append("COST_COVERAGE_TOO_LOW")
        if quant_context.calibration_status == "AVAILABLE" and quant_context.calibrated_ev_inr is not None:
            if (
                quant_context.max_loss_per_lot_inr is not None
                and quant_context.max_loss_per_lot_inr > Decimal("0")
                and quant_context.calibrated_ev_inr
                < quant_context.max_loss_per_lot_inr * quant_context.min_expectancy_ratio
            ):
                ev_pts -= 4.0
                ev_vetoes.append("CALIBRATED_EV_BELOW_HURDLE")
        if quant_context.expected_value_inr is not None:
            slip_deduct = float(quant_context.estimated_slippage_inr or Decimal("0.00"))
            ev_val = float(quant_context.expected_value_inr) - slip_deduct
            if ev_val <= 0.0:
                ev_pts -= 6.0
                ev_vetoes.append(
                    "SPREAD_SLIPPAGE_ERODES_EV"
                    if (float(quant_context.expected_value_inr) > 0.0 and slip_deduct > 0.0)
                    else "NEGATIVE_EXPECTED_VALUE"
                )
            else:
                if quant_context.max_loss_per_lot_inr is not None and quant_context.max_loss_per_lot_inr > Decimal("0"):
                    hurdle_inr = float(quant_context.max_loss_per_lot_inr * quant_context.min_expectancy_ratio)
                    if ev_val < hurdle_inr:
                        ev_pts -= 4.0
                        ev_vetoes.append("BELOW_EXPECTANCY_HURDLE_15PCT")
                if quant_context.risk_budget_inr and float(quant_context.risk_budget_inr) > 0:
                    ev_ratio = ev_val / float(quant_context.risk_budget_inr)
                    ev_pts += min(4.0, max(0.0, ev_ratio * 10.0))
        if quant_context.quarantined:
            ev_vetoes.append(quant_context.quarantine_reason or "STRATEGY_REGIME_QUARANTINED")

        ml_pts = 0.0
        ml_vetoes: list[str] = []
        if quant_context.ml_model_active and quant_context.ml_win_prob_pct is not None:
            ml_pts = max(-8.0, min(8.0, float(quant_context.ml_quality_delta or 0.0)))
            gamma_bypass = (
                spec.strategy_code == "EXPIRY_GAMMA_BLAST"
                and quant_context.gamma_blast_active
                and quant_context.gamma_blast_accelerators >= 3
            )
            if not gamma_bypass and float(quant_context.ml_win_prob_pct) < float(quant_context.ml_min_win_prob_pct):
                ml_pts -= 6.0
                ml_vetoes.append("ML_LOW_WIN_PROB")

        cal_pts = max(-8.0, min(5.0, float(quant_context.learning_calibration_pts or 0.0)))
        quant_edge_pts = max(
            -30.0, min(18.0, gex_pts + oi_pts + vrp_pts + struct_pts + macro_pts + ev_pts + cal_pts + ml_pts)
        )
        veto_reasons = list(
            dict.fromkeys(
                [
                    *gex_vetoes,
                    *oi_vetoes,
                    *vrp_vetoes,
                    *macro_vetoes,
                    *ev_vetoes,
                    *ml_vetoes,
                    *quant_context.phase4_blockers,
                    *quant_context.entry_rule_failures,
                ]
            )
        )

    raw_total = max(
        0.0,
        min(100.0, regime_pts + liq_pts + rr_pts + vol_pts + hist_pts + confluence_bonus + quant_edge_pts),
    )
    total = Decimal(str(round(raw_total, 2)))
    eff_min_rr = (
        Decimal("1.35")
        if (spec.strategy_code == "EXPIRY_GAMMA_BLAST" and len(legs) == 2)
        else spec.min_reward_to_risk
    )
    capital_feasible = True
    if quant_context is not None:
        if quant_context.sizing_lots is not None and quant_context.sizing_lots < 1:
            capital_feasible = False
        if quant_context.exposure_ok is False:
            capital_feasible = False
    meets_evidence = (
        market_regime in spec.eligible_regimes
        and min_liq >= float(spec.min_liquidity_score)
        and reward_to_risk >= eff_min_rr
        and total >= Decimal("55.00")
        and len(veto_reasons) == 0
    )
    if meets_evidence and capital_feasible:
        status = "CANDIDATE"
    elif meets_evidence:
        # Evidence passes but the trade cannot be sized (M10): distinct
        # status so shadow evidence never counts unsizeable candidates.
        status = "WAIT_CAPITAL"
    else:
        status = "WAIT"

    return StrategyScoreResult(
        total_score=total,
        status=status,
        breakdown={
            "formula_version": "v4.0.0",
            "regime_compatibility_pts": round(regime_pts, 2),
            "liquidity_spread_pts": round(liq_pts, 2),
            "reward_to_risk_pts": round(rr_pts, 2),
            "volatility_fit_pts": round(vol_pts, 2),
            "historical_expectancy_pts": round(hist_pts, 2),
            "mtf_order_flow_adj_pts": round(confluence_bonus, 2),
            "quant_edge_pts": round(quant_edge_pts, 2),
            "gex_regime": gex_regime,
            "oi_flow_bias": oi_flow_bias,
            "vrp_pct": str(vrp_pct) if vrp_pct is not None else None,
            "vix_level": str(quant_context.vix_level) if (quant_context and quant_context.vix_level) else None,
            "constituent_breadth_score": (
                quant_context.constituent_breadth_score if quant_context else None
            ),
            "learning_calibration_pts": (
                round(float(quant_context.learning_calibration_pts), 2) if quant_context else 0.0
            ),
            "ml_win_prob_pct": (
                round(float(quant_context.ml_win_prob_pct), 2)
                if (quant_context and quant_context.ml_win_prob_pct is not None)
                else None
            ),
            "ml_quality_delta": (
                round(float(quant_context.ml_quality_delta), 2) if quant_context else 0.0
            ),
            "ml_model_active": bool(quant_context.ml_model_active) if quant_context else False,
            "ml_top_drivers": quant_context.ml_top_drivers if quant_context else [],
            "veto_reasons": veto_reasons,
            "cost_coverage_ratio": (
                str(quant_context.cost_coverage_ratio)
                if (quant_context and quant_context.cost_coverage_ratio is not None)
                else None
            ),
            "round_trip_cost_inr": (
                str(quant_context.round_trip_cost_inr)
                if (quant_context and quant_context.round_trip_cost_inr is not None)
                else None
            ),
            "target_profit_inr": (
                str(quant_context.target_profit_inr)
                if (quant_context and quant_context.target_profit_inr is not None)
                else None
            ),
            "calibration_status": quant_context.calibration_status if quant_context else "UNAVAILABLE",
            "calibrated_probability": (
                round(float(quant_context.calibrated_probability), 4)
                if (quant_context and quant_context.calibrated_probability is not None)
                else None
            ),
            "calibrated_ev_inr": (
                str(quant_context.calibrated_ev_inr)
                if (quant_context and quant_context.calibrated_ev_inr is not None)
                else None
            ),
            "trend_edge_k_non_gating": (
                round(float(quant_context.trend_edge_k), 4)
                if (quant_context and quant_context.trend_edge_k is not None)
                else None
            ),
            "historical_source": hist_note,
            "min_leg_liquidity_score": round(min_liq, 2),
            "hedge_upgrade_recommended": (
                quant_context.hedge_upgrade_recommended if quant_context else False
            ),
            "hedge_upgrade_reason": (
                quant_context.hedge_upgrade_reason if quant_context else None
            ),
            "capital_feasible": capital_feasible,
            "sizing_lots": quant_context.sizing_lots if quant_context else None,
            "max_loss_per_lot_inr": (
                str(quant_context.max_loss_per_lot_inr)
                if (quant_context and quant_context.max_loss_per_lot_inr is not None)
                else None
            ),
            "managed_risk_per_lot_inr": (
                str(quant_context.managed_risk_per_lot_inr)
                if (quant_context and quant_context.managed_risk_per_lot_inr is not None)
                else None
            ),
            "stop_risk_per_lot_inr": (
                str(quant_context.stop_risk_per_lot_inr)
                if (quant_context and quant_context.stop_risk_per_lot_inr is not None)
                else None
            ),
            "premium_at_risk_per_lot_inr": (
                str(quant_context.premium_at_risk_per_lot_inr)
                if (quant_context and quant_context.premium_at_risk_per_lot_inr is not None)
                else None
            ),
        },
    )
