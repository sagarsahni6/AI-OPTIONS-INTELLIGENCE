from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import DataProvenance, TradingMode, get_settings
from app.core.time_utils import NSE_0DTE_ENTRY_CUTOFF, to_ist, utc_now
from app.models.risk import RiskCheck, RiskEvent, RiskProfile
from app.monitoring.metrics import risk_checks_rejected_total
from app.risk.profit_gates import (
    classify_strategy_sleeve,
    compute_drawdown_ladder_state,
    compute_portfolio_heat_summary,
    evaluate_iv_regime_gate,
    evaluate_net_expectancy_hurdle,
    evaluate_portfolio_stress_panel,
    is_short_vol_strategy,
)
from app.risk.sizing import (
    calculate_kelly_and_vix_adjusted_lots,
    calculate_long_option_size,
    calculate_multi_leg_size,
)


@dataclass(slots=True)
class RiskEvaluationInput:
    user_id: uuid.UUID
    execution_mode: str
    underlying_name: str
    trading_symbol: str
    instrument_active: bool
    is_eligible_fno: bool
    expiry_date: date
    lot_size: int
    freeze_quantity: int | None
    side: str  # BUY or SELL
    is_defined_risk: bool
    is_multi_leg: bool
    entry_price: Decimal
    stop_loss_price: Decimal
    target_price: Decimal
    bid_price: Decimal | None
    ask_price: Decimal | None
    live_ltp: Decimal
    quote_ts_utc: datetime
    quote_provenance: str
    available_funds_inr: Decimal
    required_margin_per_lot_inr: Decimal
    margin_is_estimated: bool
    broker_equity_inr: Decimal | None = None
    max_loss_per_lot_override_inr: Decimal | None = None
    stress_loss_per_lot_inr: Decimal | None = None
    estimated_charges_per_lot_inr: Decimal = Decimal("40.00")
    today_realized_pnl_inr: Decimal = Decimal("0.00")
    today_unrealized_pnl_inr: Decimal = Decimal("0.00")
    weekly_realized_pnl_inr: Decimal = Decimal("0.00")
    open_positions_count: int = 0
    open_exposure_inr: Decimal = Decimal("0.00")
    open_remaining_max_loss_inr: Decimal = Decimal("0.00")
    open_symbols: list[str] = field(default_factory=list)
    consecutive_losses: int = 0
    daily_lockout: bool = False
    weekly_lockout: bool = False
    broker_healthy: bool = True
    compliance_gate_passed: bool = False
    event_risk_active: bool = False
    is_equity_cash: bool = False
    trading_style: str = "INTRADAY"
    data_quality_score: Decimal | None = None
    data_quality_issues: list[str] = field(default_factory=list)
    require_data_quality_score: bool = False
    proposal_id: uuid.UUID | None = None
    now_utc: datetime | None = None
    # Phase 4 Profit Machinery inputs (all opt-in/explicit-safe on bare legacy inputs)
    strategy_code: str | None = None
    strategy_category: str | None = None
    strategy_sleeve: str | None = None
    net_expectancy_per_lot_inr: Decimal | None = None
    require_net_expectancy_gate: bool = False
    is_short_vol: bool | None = None
    is_explicit_event_structure: bool = False
    short_vol_event_blackout: bool = False
    iv_percentile: Decimal | None = None
    iv_history_status: str | None = None
    require_iv_regime_gate: bool = False
    open_risk_items: list[dict[str, Any]] = field(default_factory=list)
    portfolio_correlation_matrix: dict[str, dict[str, float]] = field(default_factory=dict)
    portfolio_net_delta: float = 0.0
    portfolio_net_gamma: float = 0.0
    portfolio_net_vega: float = 0.0
    portfolio_net_theta: float = 0.0
    candidate_net_delta_per_lot: float = 0.0
    candidate_net_gamma_per_lot: float = 0.0
    candidate_net_vega_per_lot: float = 0.0
    candidate_net_theta_per_lot: float = 0.0
    portfolio_spot_ref_price: float = 24500.0
    require_portfolio_stress_gate: bool = False
    measured_win_rate_pct: float | None = None
    measured_reward_to_risk: float | None = None
    measured_sample_count: int = 0
    vix_level: float | None = None
    vix_change_pct: float | None = None
    enforce_phase4_caps: bool = False
    enforce_drawdown_ladder: bool = False
    enforce_0dte_cutoff: bool = False
    # Phase 5 Scaling Ladder & safety-incident manual review inputs
    ladder_max_lots: int | None = None
    ladder_stage: str | None = None
    ladder_block_reason: str | None = None
    live_safety_review_required: bool = False
    live_safety_incident_reason: str | None = None
    # Position-derived sizing (adjustments): evaluate the candidate at
    # exactly this many lots; exceeding the risk-budget sizing fails R07.
    fixed_lots: int | None = None


@dataclass(slots=True)
class RiskEvaluationOutput:
    passed: bool
    computed_lots: int
    computed_quantity: int
    computed_max_loss_inr: Decimal
    computed_margin_inr: Decimal
    margin_is_estimated: bool
    failed_rules: list[str]
    check_results: dict[str, Any]


class DeterministicRiskEngine:
    """Independent 15-point pre-trade risk validator. AI models cannot override this engine."""

    def evaluate(
        self,
        profile: RiskProfile,
        req: RiskEvaluationInput,
        *,
        max_stale_ms: int | None = None,
    ) -> RiskEvaluationOutput:
        settings = get_settings()
        stale_limit_ms = max_stale_ms if max_stale_ms is not None else settings.market_data_stale_ms
        now = req.now_utc or utc_now()
        now_ist = to_ist(now)

        checks: dict[str, dict[str, Any]] = {}
        failed: list[str] = []

        def record(code: str, ok: bool, detail: str) -> None:
            checks[code] = {"passed": ok, "detail": detail}
            if not ok:
                failed.append(code)
                risk_checks_rejected_total.labels(code).inc()

        # 1. Validate instrument
        r01_ok = req.instrument_active and (req.is_eligible_fno or req.is_equity_cash) and req.lot_size > 0
        record(
            "R01_INSTRUMENT_VALID",
            r01_ok,
            (
                f"active={req.instrument_active}, eligible={req.is_eligible_fno}, "
                f"equity={req.is_equity_cash}, lot={req.lot_size}"
            ),
        )

        # 2. Validate expiry
        r02_ok = req.expiry_date >= now_ist.date()
        record("R02_EXPIRY_VALID", r02_ok, f"expiry={req.expiry_date}, today_ist={now_ist.date()}")

        # 3. Validate market data freshness & continuity quality score
        # L-08: future-dated quotes (>2s ahead) are not fresh data.
        raw_age_ms = int((now - req.quote_ts_utc).total_seconds() * 1000)
        future_dated = raw_age_ms < -2000
        age_ms = max(0, raw_age_ms)
        min_dq = Decimal(str(settings.min_symbol_data_quality_score))
        dq_missing = req.require_data_quality_score and req.data_quality_score is None
        dq_gap_bad = "GAP_DEGRADED" in req.data_quality_issues or "STALE_QUOTE" in req.data_quality_issues
        dq_score_ok = req.data_quality_score is None or req.data_quality_score >= min_dq
        r03_ok = (
            not future_dated
            and age_ms <= stale_limit_ms
            and req.quote_provenance != DataProvenance.STALE.value
            and not dq_missing
            and not dq_gap_bad
            and dq_score_ok
        )
        record(
            "R03_DATA_FRESHNESS",
            r03_ok,
            (
                f"age_ms={age_ms}, future_dated={future_dated}, provenance={req.quote_provenance}, "
                f"dq_score={req.data_quality_score}, min_dq={min_dq}"
            ),
        )

        # 4. Validate bid/ask, order-book integrity & spread
        r04_ok = False
        spread_detail = "missing bid/ask"
        book_bad_flags = {"CROSSED_BID_ASK", "ZERO_BID_OR_ASK", "DEPTH_INVERTED", "NON_POSITIVE_LTP"}
        book_issues = [f for f in req.data_quality_issues if f in book_bad_flags]
        if book_issues:
            spread_detail = f"book_integrity_error={','.join(book_issues)}"
        elif req.bid_price is not None and req.ask_price is not None:
            if req.bid_price > Decimal("0") and req.ask_price >= req.bid_price:
                mid = (req.bid_price + req.ask_price) / Decimal("2")
                spread_pct = (
                    ((req.ask_price - req.bid_price) / mid * Decimal("100")) if mid > Decimal("0") else Decimal("100")
                )
                r04_ok = spread_pct <= profile.max_bid_ask_spread_pct
                spread_detail = f"spread_pct={spread_pct:.3f}%, max={profile.max_bid_ask_spread_pct}%"
            else:
                spread_detail = f"invalid bid/ask ({req.bid_price}/{req.ask_price})"
        record("R04_BID_ASK_VALID", r04_ok, spread_detail)

        # 5. Validate entry price, stop-loss, and defined risk
        if req.is_multi_leg:
            price_ok = req.entry_price >= Decimal("0") and req.stop_loss_price > Decimal("0")
        elif req.side.upper() == "SELL":
            price_ok = (
                req.entry_price > Decimal("0")
                and req.stop_loss_price > req.entry_price
                and req.target_price > Decimal("0")
                and req.target_price < req.entry_price
            )
        else:
            price_ok = (
                req.entry_price > Decimal("0")
                and req.stop_loss_price > Decimal("0")
                and req.stop_loss_price < req.entry_price
                and req.target_price > req.entry_price
            )
        naked_ok = req.is_defined_risk or profile.allow_naked_short
        r05_ok = price_ok and naked_ok and req.live_ltp > Decimal("0")
        record(
            "R05_ENTRY_PRICE_AND_RISK_STRUCTURE",
            r05_ok,
            f"price_ok={price_ok}, defined_risk={req.is_defined_risk}, naked_allowed={profile.allow_naked_short}",
        )

        # 6 & 7. Calculate max loss & FLOOR position size based on broker equity
        if req.execution_mode == TradingMode.LIVE_APPROVAL_REQUIRED.value:
            effective_equity = req.broker_equity_inr if req.broker_equity_inr is not None else Decimal("0.00")
        else:
            effective_equity = req.broker_equity_inr if req.broker_equity_inr is not None else profile.capital_inr
        effective_equity = max(Decimal("0.00"), effective_equity)

        style_key = (req.trading_style or "INTRADAY").upper()
        style_pct = {
            "SCALPING": getattr(profile, "scalping_risk_pct", None),
            "SWING": getattr(profile, "swing_risk_pct", None),
            "INTRADAY": getattr(profile, "intraday_risk_pct", None),
        }.get(style_key)
        if style_pct is None or (style_pct == Decimal("0.50") and profile.risk_per_trade_pct != Decimal("0.50")):
            style_pct = profile.risk_per_trade_pct
        effective_risk_pct = min(style_pct, profile.max_risk_per_trade_pct)

        # Phase 4 pre-sizing classifiers (IV-regime, short-vol/debit/0DTE caps, drawdown ladder)
        eff_short_vol = (
            req.is_short_vol
            if req.is_short_vol is not None
            else is_short_vol_strategy(
                strategy_code=req.strategy_code,
                category=req.strategy_category,
                side=req.side,
                is_defined_risk=req.is_defined_risk,
            )
        )
        dte_days = max(0, (req.expiry_date - now_ist.date()).days)
        is_0dte = (not req.is_equity_cash) and (dte_days == 0)
        eff_sleeve = req.strategy_sleeve or classify_strategy_sleeve(
            strategy_code=req.strategy_code,
            category=req.strategy_category,
            trading_style=req.trading_style,
            dte_days=dte_days,
            is_short_vol=eff_short_vol,
        )
        iv_gate = evaluate_iv_regime_gate(
            is_short_vol=eff_short_vol,
            iv_percentile=req.iv_percentile,
            iv_history_status=req.iv_history_status,
            require_valid_ivp_for_short_vol=req.require_iv_regime_gate,
        )
        dd_state = compute_drawdown_ladder_state(
            current_equity_inr=effective_equity,
            peak_equity_inr=getattr(profile, "peak_equity_inr", Decimal("0.00")) or Decimal("0.00"),
            peak_drawdown_halved=bool(getattr(profile, "peak_drawdown_halved", False)),
            daily_pnl_inr=req.today_realized_pnl_inr + req.today_unrealized_pnl_inr,
            weekly_pnl_inr=req.weekly_realized_pnl_inr + req.today_unrealized_pnl_inr,
        )
        if req.enforce_phase4_caps:
            sleeve_cap_pct = (
                settings.premium_risk_per_trade_pct if eff_short_vol else settings.debit_risk_per_trade_pct
            )
            effective_risk_pct = min(effective_risk_pct, sleeve_cap_pct)
            if is_0dte:
                effective_risk_pct = min(effective_risk_pct, settings.zero_dte_risk_budget_pct)
            if iv_gate["allowed"] and Decimal("0.00") < iv_gate["size_multiplier"] < Decimal("1.00"):
                effective_risk_pct = (effective_risk_pct * iv_gate["size_multiplier"]).quantize(Decimal("0.01"))
        if req.enforce_drawdown_ladder and dd_state["size_multiplier"] < Decimal("1.00"):
            effective_risk_pct = (effective_risk_pct * dd_state["size_multiplier"]).quantize(Decimal("0.01"))

        if req.is_multi_leg:
            if req.is_defined_risk:
                per_lot_loss = req.max_loss_per_lot_override_inr or Decimal("0.00")
            else:
                # Undefined-risk structures are never sized by margin substitution; require stress loss
                per_lot_loss = req.stress_loss_per_lot_inr or Decimal("0.00")
            sizing = calculate_multi_leg_size(
                capital_inr=effective_equity,
                risk_pct=effective_risk_pct,
                max_loss_per_lot_inr=per_lot_loss,
                lot_size=req.lot_size,
                freeze_quantity=req.freeze_quantity,
            )
        elif req.side.upper() == "SELL":
            stop_dist = max(Decimal("0.00"), req.stop_loss_price - req.entry_price)
            stop_loss_est = (stop_dist * Decimal(req.lot_size) + req.estimated_charges_per_lot_inr).quantize(
                Decimal("0.01")
            )
            if req.is_defined_risk:
                per_lot_loss = stop_loss_est
            else:
                per_lot_loss = (
                    max(stop_loss_est, req.stress_loss_per_lot_inr)
                    if (req.stress_loss_per_lot_inr is not None and req.stress_loss_per_lot_inr > Decimal("0"))
                    else Decimal("0.00")
                )
            sizing = calculate_multi_leg_size(
                capital_inr=effective_equity,
                risk_pct=effective_risk_pct,
                max_loss_per_lot_inr=per_lot_loss,
                lot_size=req.lot_size,
                freeze_quantity=req.freeze_quantity,
            )
        else:
            sizing = calculate_long_option_size(
                capital_inr=effective_equity,
                risk_pct=effective_risk_pct,
                entry_price=req.entry_price,
                stop_loss_price=req.stop_loss_price,
                lot_size=req.lot_size,
                freeze_quantity=req.freeze_quantity,
                estimated_charges_per_lot=req.estimated_charges_per_lot_inr,
                is_0dte=is_0dte,
                apply_premium_floor=not req.is_equity_cash,
            )

        r06_ok = sizing.risk_per_lot_inr > Decimal("0")
        record("R06_MAX_LOSS_CALCULATED", r06_ok, f"per_lot_loss={sizing.risk_per_lot_inr}")

        kelly_notes: list[str] = []
        eff_lots = sizing.lots
        eff_qty = sizing.quantity
        eff_max_loss = sizing.total_max_loss_inr
        if (
            eff_lots >= 1
            and req.measured_sample_count >= 10
            and req.measured_win_rate_pct is not None
            and req.measured_reward_to_risk is not None
        ):
            k_res = calculate_kelly_and_vix_adjusted_lots(
                base_lots=eff_lots,
                win_rate_pct=req.measured_win_rate_pct,
                reward_to_risk=req.measured_reward_to_risk,
                sample_count=req.measured_sample_count,
                vix_level=req.vix_level,
                vix_change_pct=req.vix_change_pct,
                capital_inr=effective_equity,
                per_lot_loss_inr=sizing.risk_per_lot_inr,
            )
            eff_lots = int(k_res["adjusted_lots"])
            eff_qty = eff_lots * req.lot_size
            eff_max_loss = (sizing.risk_per_lot_inr * Decimal(eff_lots)).quantize(Decimal("0.01"))
            kelly_notes = list(k_res.get("notes") or [])

        ladder_capped = False
        if (
            req.execution_mode == TradingMode.LIVE_APPROVAL_REQUIRED.value
            and req.ladder_max_lots is not None
            and req.ladder_max_lots > 0
            and eff_lots > req.ladder_max_lots
        ):
            eff_lots = req.ladder_max_lots
            eff_qty = eff_lots * req.lot_size
            eff_max_loss = (sizing.risk_per_lot_inr * Decimal(eff_lots)).quantize(Decimal("0.01"))
            ladder_capped = True

        fixed_exceeds_budget = False
        if req.fixed_lots is not None:
            fixed_exceeds_budget = req.fixed_lots < 1 or req.fixed_lots > eff_lots
            eff_lots = max(0, req.fixed_lots)
            eff_qty = eff_lots * req.lot_size
            eff_max_loss = (sizing.risk_per_lot_inr * Decimal(eff_lots)).quantize(Decimal("0.01"))
        r07_ok = eff_lots >= 1 and eff_qty >= req.lot_size and not fixed_exceeds_budget
        if req.freeze_quantity is not None and eff_qty > req.freeze_quantity:
            r07_ok = False
        k_suffix = f", kelly={','.join(kelly_notes)}" if kelly_notes else ""
        l_suffix = f", ladder_cap={eff_lots}" if ladder_capped else ""
        f_suffix = f", fixed_lots={req.fixed_lots}" if req.fixed_lots is not None else ""
        record(
            "R07_POSITION_SIZE",
            r07_ok,
            f"lots={eff_lots}, qty={eff_qty}, reason={sizing.reason}{k_suffix}{l_suffix}{f_suffix}",
        )

        # 8. Verify capital & 9. Verify margin
        lots_dec = Decimal(max(1, eff_lots))
        required_margin = (req.required_margin_per_lot_inr * lots_dec).quantize(Decimal("0.01"))
        r08_ok = (
            effective_equity > Decimal("0")
            and req.available_funds_inr >= required_margin
            and required_margin > Decimal("0")
        )
        record(
            "R08_CAPITAL_AVAILABLE",
            r08_ok,
            f"equity={effective_equity}, available={req.available_funds_inr}, required={required_margin}",
        )

        margin_label = "ESTIMATED" if req.margin_is_estimated else "CONFIRMED"
        r09_ok = required_margin > Decimal("0") and (
            req.execution_mode != TradingMode.LIVE_APPROVAL_REQUIRED.value or not req.margin_is_estimated
        )
        record("R09_MARGIN_CHECK", r09_ok, f"margin={required_margin} ({margin_label})")

        # 10. Check daily loss limit (based on broker equity & open remaining max-loss)
        daily_limit_inr = (effective_equity * profile.daily_loss_limit_pct / Decimal("100")).quantize(
            Decimal("0.01")
        )
        current_daily_pnl = req.today_realized_pnl_inr + req.today_unrealized_pnl_inr
        worst_daily_loss = (
            max(Decimal("0.00"), -current_daily_pnl) + req.open_remaining_max_loss_inr + eff_max_loss
        )
        r10_ok = not req.daily_lockout and effective_equity > Decimal("0") and worst_daily_loss <= daily_limit_inr
        record(
            "R10_DAILY_LOSS_LIMIT",
            r10_ok,
            f"worst_loss={worst_daily_loss}, daily_limit={daily_limit_inr}, lockout={req.daily_lockout}",
        )

        # 11. Check open exposure & weekly loss limit (based on broker equity)
        weekly_limit_inr = (effective_equity * profile.weekly_loss_limit_pct / Decimal("100")).quantize(
            Decimal("0.01")
        )
        max_exposure_inr = (effective_equity * profile.max_open_exposure_pct / Decimal("100")).quantize(
            Decimal("0.01")
        )
        projected_exposure = req.open_exposure_inr + required_margin
        worst_weekly_loss = (
            max(Decimal("0.00"), -(req.weekly_realized_pnl_inr + min(Decimal("0.00"), req.today_unrealized_pnl_inr)))
            + req.open_remaining_max_loss_inr
            + eff_max_loss
        )
        r11_ok = (
            not req.weekly_lockout
            and effective_equity > Decimal("0")
            and worst_weekly_loss <= weekly_limit_inr
            and projected_exposure <= max_exposure_inr
        )
        record(
            "R11_OPEN_EXPOSURE_AND_WEEKLY",
            r11_ok,
            f"exposure={projected_exposure}/{max_exposure_inr}, weekly_loss={worst_weekly_loss}/{weekly_limit_inr}",
        )

        # 12. Check existing positions & anti-averaging
        is_duplicate = req.trading_symbol in req.open_symbols and not profile.allow_averaging_losers
        r12_ok = req.open_positions_count < profile.max_simultaneous_positions and not is_duplicate
        record(
            "R12_EXISTING_POSITIONS",
            r12_ok,
            f"open={req.open_positions_count}/{profile.max_simultaneous_positions}, duplicate={is_duplicate}",
        )

        # 13. Check trading limits (consecutive losses)
        r13_ok = req.consecutive_losses < profile.consecutive_loss_pause_count
        record(
            "R13_CONSECUTIVE_LOSS_LIMIT",
            r13_ok,
            f"consecutive_losses={req.consecutive_losses}/{profile.consecutive_loss_pause_count}",
        )

        # 14. Check expiry & event risk (cash equity CNC does not expire at 14:45 IST)
        is_expiry_day = (not req.is_equity_cash) and (req.expiry_date == now_ist.date())
        late_expiry_cutoff = is_expiry_day and now_ist.time() >= time(14, 45)
        r14_ok = not req.event_risk_active and not late_expiry_cutoff
        record(
            "R14_EXPIRY_AND_EVENT_RISK",
            r14_ok,
            f"event_risk={req.event_risk_active}, late_expiry_cutoff={late_expiry_cutoff}",
        )

        # 15. Check broker connectivity, kill switch & regulatory gate
        live_allowed = req.execution_mode != TradingMode.LIVE_APPROVAL_REQUIRED.value or req.compliance_gate_passed
        r15_ok = not profile.kill_switch_active and req.broker_healthy and live_allowed
        record(
            "R15_BROKER_KILL_SWITCH_COMPLIANCE",
            r15_ok,
            f"kill_switch={profile.kill_switch_active}, broker_healthy={req.broker_healthy}, live_ok={live_allowed}",
        )

        # 16. Net-Expectancy Hurdle (EV >= 0.15 * max_loss after full costs)
        if req.require_net_expectancy_gate or req.net_expectancy_per_lot_inr is not None:
            r16_ok, _hurdle, _ev_ratio, r16_detail = evaluate_net_expectancy_hurdle(
                expected_value_inr=req.net_expectancy_per_lot_inr,
                max_loss_inr=sizing.risk_per_lot_inr,
                min_ratio=settings.min_expectancy_to_max_loss_ratio,
            )
            record("R16_NET_EXPECTANCY", r16_ok, r16_detail)

        # 17. Three-sleeve allocation, IV-regime band & short-vol 2-day macro blackout
        if (
            req.require_iv_regime_gate
            or req.iv_percentile is not None
            or req.short_vol_event_blackout
            or req.strategy_sleeve is not None
            or req.enforce_phase4_caps
            or bool(req.open_risk_items)
        ):
            heat_res = compute_portfolio_heat_summary(
                list(req.open_risk_items),
                broker_equity_inr=effective_equity,
                correlation_matrix=req.portfolio_correlation_matrix,
                candidate_item={
                    "basket_id": None,
                    "underlying_name": req.underlying_name.upper(),
                    "risk_inr": str(eff_max_loss),
                    "sleeve": eff_sleeve,
                    "is_short_vol": eff_short_vol,
                    "is_zero_dte": is_0dte,
                },
            )
            sleeve_info = heat_res["sleeves"].get(eff_sleeve, {})
            sleeve_ok = bool(sleeve_info.get("within_budget", True))
            iv_ok = (not (req.require_iv_regime_gate or req.iv_percentile is not None)) or bool(iv_gate["allowed"])
            sv_blackout_bad = eff_short_vol and req.short_vol_event_blackout and not req.is_explicit_event_structure
            heat_ok = bool(heat_res["within_heat_limit"])
            r17_ok = iv_ok and (not sv_blackout_bad) and sleeve_ok and heat_ok
            record(
                "R17_SLEEVE_IV_AND_HEAT",
                r17_ok,
                (
                    f"sleeve={eff_sleeve}({sleeve_ok}), iv={iv_gate['regime_band']}({iv_ok}), "
                    f"short_vol_blackout={sv_blackout_bad}, "
                    f"heat={heat_res['projected_heat_pct']}%/{heat_res['heat_limit_pct']}%"
                ),
            )
        else:
            heat_res = None

        # 18. Portfolio Greeks & Pre-trade Stress Panel (spot +-2/3/5%, vol +10pts, gap-through-stop)
        if req.require_portfolio_stress_gate or (
            abs(req.portfolio_net_delta)
            + abs(req.portfolio_net_gamma)
            + abs(req.portfolio_net_vega)
            + abs(req.candidate_net_delta_per_lot)
            > 0.0
        ):
            proj_delta = req.portfolio_net_delta + (req.candidate_net_delta_per_lot * float(max(1, eff_lots)))
            proj_gamma = req.portfolio_net_gamma + (req.candidate_net_gamma_per_lot * float(max(1, eff_lots)))
            proj_vega = req.portfolio_net_vega + (req.candidate_net_vega_per_lot * float(max(1, eff_lots)))
            proj_theta = req.portfolio_net_theta + (req.candidate_net_theta_per_lot * float(max(1, eff_lots)))
            stress_panel = evaluate_portfolio_stress_panel(
                net_delta=proj_delta,
                net_gamma=proj_gamma,
                net_vega=proj_vega,
                net_theta_per_day=proj_theta,
                spot_ref_price=req.portfolio_spot_ref_price,
                open_risk_at_sl_inr=float(req.open_remaining_max_loss_inr + eff_max_loss),
                broker_equity_inr=effective_equity,
            )
            r18_ok = (not req.require_portfolio_stress_gate) or bool(stress_panel["passed"])
            if not bool(stress_panel["passed"]) and req.require_portfolio_stress_gate:
                r18_ok = False
            record(
                "R18_PORTFOLIO_GREEKS_AND_STRESS",
                r18_ok,
                (
                    f"breaches={','.join(stress_panel['breaches']) or 'NONE'}, "
                    f"worst_stress={stress_panel['worst_stress_loss_pct']}%/{stress_panel['max_stress_loss_pct']}%"
                ),
            )

        # 19. Drawdown ladder halts & 0DTE 13:30 IST cutoff + 0.5% 0DTE budget
        if req.enforce_drawdown_ladder or req.enforce_0dte_cutoff:
            halt_dd = bool(dd_state["trading_halted"]) if req.enforce_drawdown_ladder else False
            late_0dte = req.enforce_0dte_cutoff and is_0dte and now_ist.time() > NSE_0DTE_ENTRY_CUTOFF
            zero_dte_ok = True
            if is_0dte and req.enforce_0dte_cutoff and heat_res is not None:
                zero_dte_ok = bool(heat_res["within_zero_dte_budget"])
            r19_ok = (not halt_dd) and (not late_0dte) and zero_dte_ok
            record(
                "R19_DRAWDOWN_AND_0DTE_DISCIPLINE",
                r19_ok,
                (
                    f"dd_halt={halt_dd} ({','.join(dd_state['reasons']) or 'OK'}), "
                    f"late_0dte={late_0dte}, zero_dte_budget_ok={zero_dte_ok}"
                ),
            )

        # 20. Scaling ladder stage cap & safety-incident manual review gate (LIVE mode)
        if req.execution_mode == TradingMode.LIVE_APPROVAL_REQUIRED.value and (
            req.live_safety_review_required
            or req.ladder_block_reason is not None
            or req.ladder_max_lots is not None
        ):
            r20_ok = (
                not req.live_safety_review_required
                and req.ladder_block_reason is None
                and (req.ladder_max_lots is None or req.ladder_max_lots >= 1)
            )
            record(
                "R20_SCALING_LADDER_AND_SAFETY",
                r20_ok,
                (
                    f"safety_review_required={req.live_safety_review_required}, "
                    f"stage={req.ladder_stage or 'UNENFORCED'}, "
                    f"max_lots={req.ladder_max_lots}, "
                    f"block={req.ladder_block_reason or req.live_safety_incident_reason or 'NONE'}"
                ),
            )

        passed = len(failed) == 0
        return RiskEvaluationOutput(
            passed=passed,
            computed_lots=eff_lots if passed else 0,
            computed_quantity=eff_qty if passed else 0,
            computed_max_loss_inr=eff_max_loss,
            computed_margin_inr=required_margin,
            margin_is_estimated=req.margin_is_estimated,
            failed_rules=failed,
            check_results=checks,
        )

    async def evaluate_and_record(
        self,
        db: AsyncSession,
        profile: RiskProfile,
        req: RiskEvaluationInput,
    ) -> RiskEvaluationOutput:
        result = self.evaluate(profile, req)
        db.add(
            RiskCheck(
                proposal_id=req.proposal_id,
                user_id=req.user_id,
                passed=result.passed,
                computed_quantity=result.computed_quantity,
                computed_max_loss_inr=result.computed_max_loss_inr,
                failed_rules=result.failed_rules,
                check_results=result.check_results,
                checked_at=utc_now(),
            )
        )
        if not result.passed:
            db.add(
                RiskEvent(
                    user_id=req.user_id,
                    event_type="RISK_CHECK_REJECTED",
                    severity="WARNING",
                    message=f"Blocked {req.trading_symbol}: {', '.join(result.failed_rules)}",
                    metadata_payload={"failed_rules": result.failed_rules},
                    occurred_at=utc_now(),
                )
            )
        await db.commit()
        return result
