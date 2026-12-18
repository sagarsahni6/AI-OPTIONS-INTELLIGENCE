from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import DataProvenance, TradingMode, get_settings
from app.core.time_utils import to_ist, utc_now
from app.models.risk import RiskCheck, RiskEvent, RiskProfile
from app.monitoring.metrics import risk_checks_rejected_total
from app.risk.sizing import calculate_long_option_size, calculate_multi_leg_size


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
        age_ms = max(0, int((now - req.quote_ts_utc).total_seconds() * 1000))
        min_dq = Decimal(str(settings.min_symbol_data_quality_score))
        dq_missing = req.require_data_quality_score and req.data_quality_score is None
        dq_gap_bad = "GAP_DEGRADED" in req.data_quality_issues or "STALE_QUOTE" in req.data_quality_issues
        dq_score_ok = req.data_quality_score is None or req.data_quality_score >= min_dq
        r03_ok = (
            age_ms <= stale_limit_ms
            and req.quote_provenance != DataProvenance.STALE.value
            and not dq_missing
            and not dq_gap_bad
            and dq_score_ok
        )
        record(
            "R03_DATA_FRESHNESS",
            r03_ok,
            (
                f"age_ms={age_ms}, provenance={req.quote_provenance}, "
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
            )

        r06_ok = sizing.risk_per_lot_inr > Decimal("0")
        record("R06_MAX_LOSS_CALCULATED", r06_ok, f"per_lot_loss={sizing.risk_per_lot_inr}")

        r07_ok = sizing.lots >= 1 and sizing.quantity >= req.lot_size
        if req.freeze_quantity is not None and sizing.quantity > req.freeze_quantity:
            r07_ok = False
        record("R07_POSITION_SIZE", r07_ok, f"lots={sizing.lots}, qty={sizing.quantity}, reason={sizing.reason}")

        # 8. Verify capital & 9. Verify margin
        lots_dec = Decimal(max(1, sizing.lots))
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
            max(Decimal("0.00"), -current_daily_pnl) + req.open_remaining_max_loss_inr + sizing.total_max_loss_inr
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
            + sizing.total_max_loss_inr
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

        passed = len(failed) == 0
        return RiskEvaluationOutput(
            passed=passed,
            computed_lots=sizing.lots if passed else 0,
            computed_quantity=sizing.quantity if passed else 0,
            computed_max_loss_inr=sizing.total_max_loss_inr,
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
