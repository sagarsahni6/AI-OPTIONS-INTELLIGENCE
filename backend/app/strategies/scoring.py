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
    constituent_breadth_score: float | None = None
    expiry_dte_days: int | None = None
    learning_calibration_pts: float = 0.0
    expected_value_inr: Decimal | None = None
    prob_of_profit_pct: Decimal | None = None
    risk_budget_inr: Decimal | None = None
    macd_histogram: Decimal | None = None
    vwap_upper_1sd: Decimal | None = None
    vwap_lower_1sd: Decimal | None = None
    fii_net_bias: str | None = None
    entry_rule_failures: list[str] = field(default_factory=list)
    quarantined: bool = False
    quarantine_reason: str | None = None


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
                if 0.0 <= dist_pct < 0.35 and net_gex > 0 and pos_label == "CALL_WRITING_RESISTANCE":
                    vetoes.append("SPOT_PINNED_UNDER_CALL_WALL")
                elif dist_pct >= 0.75:
                    pts += 1.5
            elif direction == "BEARISH" and ctx.oi_support_strike is not None:
                sup_k = float(ctx.oi_support_strike)
                dist_pct = (spot - sup_k) / spot * 100.0
                if 0.0 <= dist_pct < 0.35 and net_gex > 0 and pos_label == "PUT_WRITING_SUPPORT":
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

    if vix_chg is not None and vix_chg >= 5.0:
        if spec.category == "DEFINED_RISK_SELLING" and spec.strategy_code != "CALENDAR_IV_TERM_SPREAD":
            pts -= 5.0
            vetoes.append("VIX_SPIKE_CREDIT_HAZARD")
        elif spec.strategy_code == "LOW_IV_BB_SQUEEZE_STRADDLE":
            pts += 3.0

    if breadth is not None:
        if direction == "BULLISH":
            if breadth >= 30.0:
                pts += 2.5
            elif breadth <= -45.0:
                pts -= 4.5
                if spec.category in {"BUYING", "SCALPING"} and len(legs) == 1:
                    vetoes.append("OPPOSING_HEAVYWEIGHT_BREADTH")
        elif direction == "BEARISH":
            if breadth <= -30.0:
                pts += 2.5
            elif breadth >= 45.0:
                pts -= 4.5
                if spec.category in {"BUYING", "SCALPING"} and len(legs) == 1:
                    vetoes.append("OPPOSING_HEAVYWEIGHT_BREADTH")

    if spec.strategy_code == "EXPIRY_ZERO_DTE_DECAY" and ctx.expiry_dte_days is not None and ctx.expiry_dte_days > 0:
        vetoes.append("REQUIRES_ZERO_DTE_EXPIRY")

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

    if spot > 0 and ctx.max_pain_strike is not None and spec.category == "DEFINED_RISK_SELLING":
        mp_dist_pct = abs(spot - float(ctx.max_pain_strike)) / spot * 100.0
        if mp_dist_pct <= 0.45 and vp.get("price_position") == "INSIDE_VA":
            pts += 2.5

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

    if ctx.fii_net_bias in {"BULLISH", "BEARISH"} and direction in {"BULLISH", "BEARISH"}:
        pts += 1.5 if ctx.fii_net_bias == direction else -1.5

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
            vol_pts = 15.0 if iv_diff >= 0 else 8.0
            vol_pts = 15.0 if iv_diff >= 1.5 else (11.0 if iv_diff >= 0.0 else 5.0)
        else:
            vol_pts = 15.0 if iv_diff <= 4.0 else 7.0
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
        cal_pts = max(-5.0, min(5.0, float(quant_context.learning_calibration_pts or 0.0)))
        quant_edge_pts = max(-15.0, min(15.0, gex_pts + oi_pts + vrp_pts + struct_pts + macro_pts + cal_pts))
        veto_reasons = list(dict.fromkeys([*gex_vetoes, *oi_vetoes, *vrp_vetoes, *macro_vetoes]))
        ev_pts = 0.0
        ev_vetoes: list[str] = []
        if quant_context.expected_value_inr is not None:
            ev_val = float(quant_context.expected_value_inr)
            if ev_val <= 0.0:
                ev_pts -= 6.0
                ev_vetoes.append("NEGATIVE_EXPECTED_VALUE")
            elif quant_context.risk_budget_inr and float(quant_context.risk_budget_inr) > 0:
                ev_ratio = ev_val / float(quant_context.risk_budget_inr)
                ev_pts += min(4.0, max(0.0, ev_ratio * 10.0))
        if quant_context.quarantined:
            ev_vetoes.append(quant_context.quarantine_reason or "STRATEGY_REGIME_QUARANTINED")

        cal_pts = max(-8.0, min(5.0, float(quant_context.learning_calibration_pts or 0.0)))
        quant_edge_pts = max(-30.0, min(15.0, gex_pts + oi_pts + vrp_pts + struct_pts + macro_pts + ev_pts + cal_pts))
        veto_reasons = list(
            dict.fromkeys(
                [*gex_vetoes, *oi_vetoes, *vrp_vetoes, *macro_vetoes, *ev_vetoes, *quant_context.entry_rule_failures]
            )
        )

    raw_total = max(
        0.0,
        min(100.0, regime_pts + liq_pts + rr_pts + vol_pts + hist_pts + confluence_bonus + quant_edge_pts),
    )
    total = Decimal(str(round(raw_total, 2)))
    meets_evidence = (
        market_regime in spec.eligible_regimes
        and min_liq >= float(spec.min_liquidity_score)
        and reward_to_risk >= spec.min_reward_to_risk
        and total >= Decimal("55.00")
        and len(veto_reasons) == 0
    )

    return StrategyScoreResult(
        total_score=total,
        status="CANDIDATE" if meets_evidence else "WAIT",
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
            "veto_reasons": veto_reasons,
            "historical_source": hist_note,
            "min_leg_liquidity_score": round(min_liq, 2),
        },
    )
