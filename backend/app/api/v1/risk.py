from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.phase6_governance import evaluate_phase6_governance_report
from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_fresh_mfa, require_roles, verify_fresh_mfa_step_up
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole, get_settings
from app.core.exceptions import SafetyViolationError
from app.core.time_utils import IST, utc_now
from app.database.session import get_db_session
from app.intel.event_engine import evaluate_event_engine_decisions
from app.models.paper import PaperAccount
from app.models.risk import DailyRiskSnapshot, RiskEvent, RiskProfile
from app.models.user import User
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import (
    activate_kill_switch,
    count_open_baskets,
    deactivate_kill_switch,
    get_or_create_risk_profile,
)
from app.risk.profit_gates import (
    PROFILE_TIER_SMALL_ACCOUNT,
    apply_due_risk_limit_updates,
    apply_small_account_preset,
    apply_standard_preset,
    compute_drawdown_ladder_state,
    detect_loosened_risk_limits,
    evaluate_portfolio_stress_panel,
    next_nse_trading_date,
)
from app.risk.state import compute_live_risk_state
from app.strategies.scaling_ladder import list_strategy_scaling_ladders

router = APIRouter(prefix="/risk", tags=["Risk"])


class UpdateRiskLimitsRequest(BaseModel):
    capital_inr: Decimal = Field(gt=Decimal("0"))
    risk_per_trade_pct: Decimal = Field(gt=Decimal("0"), le=Decimal("5.00"))
    max_risk_per_trade_pct: Decimal = Field(gt=Decimal("0"), le=Decimal("5.00"))
    scalping_risk_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("5.00"))
    intraday_risk_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("5.00"))
    swing_risk_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("5.00"))
    daily_loss_limit_pct: Decimal = Field(gt=Decimal("0"), le=Decimal("10.00"))
    weekly_loss_limit_pct: Decimal = Field(gt=Decimal("0"), le=Decimal("20.00"))
    max_simultaneous_positions: int = Field(ge=1, le=10)
    consecutive_loss_pause_count: int = Field(ge=1, le=5)
    max_open_exposure_pct: Decimal = Field(gt=Decimal("0"), le=Decimal("100.00"))
    max_bid_ask_spread_pct: Decimal = Field(gt=Decimal("0"), le=Decimal("10.00"))
    allow_naked_short: bool = False
    allow_averaging_losers: bool = False
    confirmed: bool = False
    # Optional preset tier. When it differs from the stored tier, the server
    # loads that tier's preset values for the preset-controlled fields below
    # (client-sent numbers for those fields are ignored) and runs them
    # through the same confirmation / MFA / next-session loosening rules.
    profile_tier: str | None = Field(default=None, pattern="^(STANDARD|SMALL_ACCOUNT)$")


# Fields a tier preset controls. A tier switch replaces any queued
# next-session values for these fields with the new preset's values.
_TIER_PRESET_FIELDS = (
    "risk_per_trade_pct",
    "max_risk_per_trade_pct",
    "scalping_risk_pct",
    "intraday_risk_pct",
    "swing_risk_pct",
    "daily_loss_limit_pct",
    "weekly_loss_limit_pct",
    "max_simultaneous_positions",
)


class KillSwitchActionRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


class ClearSafetyReviewRequest(BaseModel):
    resolution_notes: str = Field(min_length=5, max_length=500)
    confirmed: bool = False


class EvaluateSampleRiskRequest(BaseModel):
    underlying_name: str = "NIFTY"
    trading_symbol: str
    expiry_date: date
    lot_size: int = Field(ge=1)
    entry_price: Decimal = Field(gt=Decimal("0"))
    stop_loss_price: Decimal = Field(gt=Decimal("0"))
    target_price: Decimal = Field(gt=Decimal("0"))
    bid_price: Decimal = Field(gt=Decimal("0"))
    ask_price: Decimal = Field(gt=Decimal("0"))
    is_defined_risk: bool = True
    is_multi_leg: bool = False
    required_margin_per_lot_inr: Decimal = Field(gt=Decimal("0"))


@router.get("/status")
async def get_risk_status(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    profile = await get_or_create_risk_profile(db, current_user.id)
    await apply_due_risk_limit_updates(db, profile)
    settings = get_settings()
    mode_key = "LIVE" if settings.trading_mode.value.startswith("LIVE") else "PAPER"
    today_ist = utc_now().astimezone(IST).date()
    snap = await db.scalar(
        select(DailyRiskSnapshot).where(
            DailyRiskSnapshot.user_id == current_user.id,
            DailyRiskSnapshot.trading_date == today_ist,
            DailyRiskSnapshot.execution_mode == mode_key,
        )
    )
    paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == current_user.id))
    open_positions = await count_open_baskets(
        db,
        user_id=current_user.id,
        execution_mode=mode_key,
        paper_account_id=paper_acc.id if paper_acc else None,
    )
    live_state = await compute_live_risk_state(
        db,
        broker=get_broker_adapter(),
        user_id=current_user.id,
        execution_mode=settings.trading_mode.value,
        profile=profile,
    )
    dd_state = compute_drawdown_ladder_state(
        current_equity_inr=live_state.broker_equity_inr,
        peak_equity_inr=profile.peak_equity_inr,
        peak_drawdown_halved=profile.peak_drawdown_halved,
        daily_pnl_inr=live_state.today_realized_pnl_inr + live_state.today_unrealized_pnl_inr,
        weekly_pnl_inr=live_state.weekly_realized_pnl_inr + live_state.today_unrealized_pnl_inr,
    )
    profile.peak_equity_inr = dd_state["peak_equity_inr"]
    profile.peak_drawdown_halved = bool(dd_state["peak_drawdown_halved"])

    await db.commit()
    return {
        "capital_inr": str(profile.capital_inr.quantize(Decimal("0.01"))),
        "profile_tier": profile.profile_tier,
        "kill_switch_active": profile.kill_switch_active,
        "open_positions": open_positions,
        "max_simultaneous_positions": profile.max_simultaneous_positions,
        "daily_loss_limit_inr": str(
            (profile.capital_inr * profile.daily_loss_limit_pct / Decimal("100")).quantize(Decimal("0.01"))
        ),
        "weekly_loss_limit_inr": str(
            (profile.capital_inr * profile.weekly_loss_limit_pct / Decimal("100")).quantize(Decimal("0.01"))
        ),
        "consecutive_losses": snap.consecutive_losses if snap else 0,
        "daily_lockout_triggered": snap.daily_lockout_triggered if snap else False,
        "weekly_lockout_triggered": snap.weekly_lockout_triggered if snap else False,
        "allow_naked_short": profile.allow_naked_short,
        "allow_averaging_losers": profile.allow_averaging_losers,
        "execution_mode": mode_key,
        "drawdown_ladder": {
            "trading_halted": dd_state["trading_halted"],
            "stop_day": dd_state["stop_day"],
            "stop_week": dd_state["stop_week"],
            "size_multiplier": str(dd_state["size_multiplier"]),
            "peak_equity_inr": str(dd_state["peak_equity_inr"]),
            "peak_drawdown_pct": str(dd_state["peak_drawdown_pct"]),
            "peak_drawdown_halved": dd_state["peak_drawdown_halved"],
            "daily_pnl_pct": str(dd_state["daily_pnl_pct"]),
            "weekly_pnl_pct": str(dd_state["weekly_pnl_pct"]),
            "reasons": dd_state["reasons"],
        },
        "pending_risk_limits": profile.pending_risk_limits,
        "pending_limits_effective_date": (
            profile.pending_limits_effective_date.isoformat() if profile.pending_limits_effective_date else None
        ),
        "live_safety_review_required": bool(profile.live_safety_review_required),
        "live_safety_incident_reason": profile.live_safety_incident_reason,
        "live_safety_incident_at": (
            profile.live_safety_incident_at.isoformat() if profile.live_safety_incident_at else None
        ),
        "live_safety_reviewed_at": (
            profile.live_safety_reviewed_at.isoformat() if profile.live_safety_reviewed_at else None
        ),
    }


@router.get("/limits")
async def get_risk_limits(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    profile = await get_or_create_risk_profile(db, current_user.id)
    await apply_due_risk_limit_updates(db, profile)
    await db.commit()
    return {
        "capital_inr": str(profile.capital_inr.quantize(Decimal("0.01"))),
        "profile_tier": profile.profile_tier,
        "risk_per_trade_pct": str(profile.risk_per_trade_pct),
        "max_risk_per_trade_pct": str(profile.max_risk_per_trade_pct),
        "scalping_risk_pct": str(profile.scalping_risk_pct),
        "intraday_risk_pct": str(profile.intraday_risk_pct),
        "swing_risk_pct": str(profile.swing_risk_pct),
        "daily_loss_limit_pct": str(profile.daily_loss_limit_pct),
        "weekly_loss_limit_pct": str(profile.weekly_loss_limit_pct),
        "max_simultaneous_positions": profile.max_simultaneous_positions,
        "consecutive_loss_pause_count": profile.consecutive_loss_pause_count,
        "max_open_exposure_pct": str(profile.max_open_exposure_pct),
        "max_bid_ask_spread_pct": str(profile.max_bid_ask_spread_pct),
        "allow_naked_short": profile.allow_naked_short,
        "allow_averaging_losers": profile.allow_averaging_losers,
        "kill_switch_active": profile.kill_switch_active,
        "peak_equity_inr": str(profile.peak_equity_inr.quantize(Decimal("0.01"))),
        "peak_drawdown_halved": profile.peak_drawdown_halved,
        "pending_risk_limits": profile.pending_risk_limits,
        "pending_limits_effective_date": (
            profile.pending_limits_effective_date.isoformat() if profile.pending_limits_effective_date else None
        ),
        "live_safety_review_required": bool(profile.live_safety_review_required),
        "live_safety_incident_reason": profile.live_safety_incident_reason,
        "live_safety_incident_at": (
            profile.live_safety_incident_at.isoformat() if profile.live_safety_incident_at else None
        ),
        "live_safety_reviewed_at": (
            profile.live_safety_reviewed_at.isoformat() if profile.live_safety_reviewed_at else None
        ),
    }


@router.put("/limits")
async def update_risk_limits(
    payload: UpdateRiskLimitsRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    if not payload.confirmed:
        raise SafetyViolationError(
            "Modifying risk limits requires explicit confirmation (confirmed=true)",
            code="CONFIRMATION_REQUIRED",
        )

    profile = await get_or_create_risk_profile(db, current_user.id)
    await apply_due_risk_limit_updates(db, profile)

    # Tier switch: load the target tier's preset values server-side so the
    # preset is authoritative, then let the raise/loosening machinery below
    # treat them like any other edit (MFA step-up on a raise, loosened
    # values deferred to the next session). The tier flag itself applies
    # immediately: it only adds selectivity (width cap, credit floors,
    # routing), while any looser numeric limit still waits for its
    # effective session. Queued next-session values for preset fields are
    # superseded by the new preset.
    tier_change: dict[str, str] | None = None
    if payload.profile_tier is not None and payload.profile_tier != profile.profile_tier:
        preset = RiskProfile(user_id=current_user.id)
        if payload.profile_tier == PROFILE_TIER_SMALL_ACCOUNT:
            apply_small_account_preset(preset)
        else:
            apply_standard_preset(preset)
        for field_name in _TIER_PRESET_FIELDS:
            setattr(payload, field_name, getattr(preset, field_name))
        tier_change = {"from": profile.profile_tier, "to": payload.profile_tier}
        profile.profile_tier = payload.profile_tier
        if profile.pending_risk_limits:
            remaining_pending = {
                k: v for k, v in profile.pending_risk_limits.items() if k not in _TIER_PRESET_FIELDS
            }
            profile.pending_risk_limits = remaining_pending or None
            if not remaining_pending:
                profile.pending_limits_effective_date = None

    # Cross-field check runs after any tier preset has been loaded, so a
    # tier switch is judged on the preset values it will actually apply.
    if payload.risk_per_trade_pct > payload.max_risk_per_trade_pct:
        raise SafetyViolationError("risk_per_trade_pct cannot exceed max_risk_per_trade_pct")

    is_raise = any(
        [
            payload.capital_inr > profile.capital_inr,
            payload.risk_per_trade_pct > profile.risk_per_trade_pct,
            payload.max_risk_per_trade_pct > profile.max_risk_per_trade_pct,
            payload.scalping_risk_pct is not None and payload.scalping_risk_pct > profile.scalping_risk_pct,
            payload.intraday_risk_pct is not None and payload.intraday_risk_pct > profile.intraday_risk_pct,
            payload.swing_risk_pct is not None and payload.swing_risk_pct > profile.swing_risk_pct,
            payload.daily_loss_limit_pct > profile.daily_loss_limit_pct,
            payload.weekly_loss_limit_pct > profile.weekly_loss_limit_pct,
            payload.max_simultaneous_positions > profile.max_simultaneous_positions,
            payload.consecutive_loss_pause_count > profile.consecutive_loss_pause_count,
            payload.max_open_exposure_pct > profile.max_open_exposure_pct,
            payload.max_bid_ask_spread_pct > profile.max_bid_ask_spread_pct,
            not profile.allow_naked_short and payload.allow_naked_short,
            not profile.allow_averaging_losers and payload.allow_averaging_losers,
        ]
    )
    if is_raise:
        await verify_fresh_mfa_step_up(request, current_user, db)

    loosened_fields = detect_loosened_risk_limits(
        profile,
        risk_per_trade_pct=payload.risk_per_trade_pct,
        max_risk_per_trade_pct=payload.max_risk_per_trade_pct,
        scalping_risk_pct=payload.scalping_risk_pct,
        intraday_risk_pct=payload.intraday_risk_pct,
        swing_risk_pct=payload.swing_risk_pct,
        daily_loss_limit_pct=payload.daily_loss_limit_pct,
        weekly_loss_limit_pct=payload.weekly_loss_limit_pct,
        max_simultaneous_positions=payload.max_simultaneous_positions,
        consecutive_loss_pause_count=payload.consecutive_loss_pause_count,
        max_open_exposure_pct=payload.max_open_exposure_pct,
        max_bid_ask_spread_pct=payload.max_bid_ask_spread_pct,
        allow_naked_short=payload.allow_naked_short,
        allow_averaging_losers=payload.allow_averaging_losers,
    )
    defer_loosening = get_settings().risk_loosening_next_session_only and bool(loosened_fields)

    old_capital = profile.capital_inr
    profile.capital_inr = payload.capital_inr
    if "risk_per_trade_pct" not in loosened_fields or not defer_loosening:
        profile.risk_per_trade_pct = payload.risk_per_trade_pct
    if "max_risk_per_trade_pct" not in loosened_fields or not defer_loosening:
        profile.max_risk_per_trade_pct = payload.max_risk_per_trade_pct
    eff_max_risk = profile.max_risk_per_trade_pct
    if payload.scalping_risk_pct is not None and ("scalping_risk_pct" not in loosened_fields or not defer_loosening):
        profile.scalping_risk_pct = min(payload.scalping_risk_pct, eff_max_risk)
    if payload.intraday_risk_pct is not None and ("intraday_risk_pct" not in loosened_fields or not defer_loosening):
        profile.intraday_risk_pct = min(payload.intraday_risk_pct, eff_max_risk)
    if payload.swing_risk_pct is not None and ("swing_risk_pct" not in loosened_fields or not defer_loosening):
        profile.swing_risk_pct = min(payload.swing_risk_pct, eff_max_risk)
    if "daily_loss_limit_pct" not in loosened_fields or not defer_loosening:
        profile.daily_loss_limit_pct = payload.daily_loss_limit_pct
    if "weekly_loss_limit_pct" not in loosened_fields or not defer_loosening:
        profile.weekly_loss_limit_pct = payload.weekly_loss_limit_pct
    if "max_simultaneous_positions" not in loosened_fields or not defer_loosening:
        profile.max_simultaneous_positions = payload.max_simultaneous_positions
    if "consecutive_loss_pause_count" not in loosened_fields or not defer_loosening:
        profile.consecutive_loss_pause_count = payload.consecutive_loss_pause_count
    if "max_open_exposure_pct" not in loosened_fields or not defer_loosening:
        profile.max_open_exposure_pct = payload.max_open_exposure_pct
    if "max_bid_ask_spread_pct" not in loosened_fields or not defer_loosening:
        profile.max_bid_ask_spread_pct = payload.max_bid_ask_spread_pct
    if "allow_naked_short" not in loosened_fields or not defer_loosening:
        profile.allow_naked_short = payload.allow_naked_short
    if "allow_averaging_losers" not in loosened_fields or not defer_loosening:
        profile.allow_averaging_losers = payload.allow_averaging_losers

    if defer_loosening:
        eff_date = next_nse_trading_date(utc_now().astimezone(IST).date())
        merged_pending = dict(profile.pending_risk_limits or {})
        merged_pending.update(loosened_fields)
        profile.pending_risk_limits = merged_pending
        profile.pending_limits_effective_date = eff_date

    paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == current_user.id))
    if paper_acc is not None and payload.capital_inr != old_capital:
        delta = (payload.capital_inr - old_capital).quantize(Decimal("0.01"))
        paper_acc.initial_capital_inr = payload.capital_inr
        paper_acc.cash_balance_inr = max(
            Decimal("0.00"), (paper_acc.cash_balance_inr + delta).quantize(Decimal("0.01"))
        )

    db.add(
        RiskEvent(
            user_id=current_user.id,
            event_type="RISK_LIMIT_LOOSENING_DEFERRED" if defer_loosening else "RISK_LIMITS_UPDATED",
            severity="WARNING" if defer_loosening else "INFO",
            message=(
                (
                    f"Risk tier switched {tier_change['from']} -> {tier_change['to']}; "
                    if tier_change
                    else ""
                )
                + (
                    f"loosened preset limits deferred to next session ({profile.pending_limits_effective_date}); "
                    "tier selectivity and tightenings applied immediately"
                    if defer_loosening
                    else "risk profile limits updated with confirmation"
                )
            ),
            metadata_payload={
                **payload.model_dump(mode="json"),
                "deferred_fields": loosened_fields,
                "tier_change": tier_change,
            },
            occurred_at=utc_now(),
        )
    )
    await record_audit_log(
        db,
        action="RISK_LIMIT_LOOSENING_DEFERRED" if defer_loosening else "RISK_LIMITS_UPDATED",
        resource_type="risk_profile",
        actor_user_id=current_user.id,
        resource_id=str(profile.id),
        details={**payload.model_dump(mode="json"), "deferred_fields": loosened_fields, "tier_change": tier_change},
    )
    await db.commit()
    out = await get_risk_limits(current_user, db)
    return {
        **out,
        "loosening_deferred": defer_loosening,
        "deferred_fields": loosened_fields,
        "tier_change": tier_change,
    }


@router.get("/events")
async def list_risk_events(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=30, ge=1, le=200),
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(RiskEvent)
            .where(RiskEvent.user_id == current_user.id)
            .order_by(desc(RiskEvent.occurred_at))
            .limit(limit)
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "event_type": r.event_type,
            "severity": r.severity,
            "message": r.message,
            "metadata_payload": r.metadata_payload,
            "occurred_at": r.occurred_at.isoformat(),
        }
        for r in rows
    ]


@router.post("/evaluate")
async def evaluate_risk(
    payload: EvaluateSampleRiskRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    settings = get_settings()
    profile = await get_or_create_risk_profile(db, current_user.id)
    paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == current_user.id))
    avail = paper_acc.cash_balance_inr if paper_acc else profile.capital_inr

    res = await DeterministicRiskEngine().evaluate_and_record(
        db,
        profile,
        RiskEvaluationInput(
            user_id=current_user.id,
            execution_mode=settings.trading_mode.value,
            underlying_name=payload.underlying_name,
            trading_symbol=payload.trading_symbol,
            instrument_active=True,
            is_eligible_fno=True,
            expiry_date=payload.expiry_date,
            lot_size=payload.lot_size,
            freeze_quantity=1800,
            side="BUY",
            is_defined_risk=payload.is_defined_risk,
            is_multi_leg=payload.is_multi_leg,
            entry_price=payload.entry_price,
            stop_loss_price=payload.stop_loss_price,
            target_price=payload.target_price,
            bid_price=payload.bid_price,
            ask_price=payload.ask_price,
            live_ltp=payload.entry_price,
            quote_ts_utc=utc_now(),
            quote_provenance="PAPER",
            available_funds_inr=avail,
            required_margin_per_lot_inr=payload.required_margin_per_lot_inr,
            margin_is_estimated=True,
        ),
    )
    return {
        "passed": res.passed,
        "computed_lots": res.computed_lots,
        "computed_quantity": res.computed_quantity,
        "computed_max_loss_inr": str(res.computed_max_loss_inr),
        "computed_margin_inr": str(res.computed_margin_inr),
        "margin_is_estimated": res.margin_is_estimated,
        "failed_rules": res.failed_rules,
        "check_results": res.check_results,
    }


@router.post("/kill-switch/activate")
async def activate_kill_switch_endpoint(
    payload: KillSwitchActionRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await activate_kill_switch(
        db,
        user_id=current_user.id,
        trigger_source="MANUAL",
        reason=payload.reason,
        broker=get_broker_adapter(),
    )


@router.post("/kill-switch/deactivate")
async def deactivate_kill_switch_endpoint(
    payload: KillSwitchActionRequest,
    current_user: Annotated[User, Depends(require_fresh_mfa(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await deactivate_kill_switch(db, user_id=current_user.id, reason=payload.reason)


@router.post("/safety-review/clear")
async def clear_safety_review_endpoint(
    payload: ClearSafetyReviewRequest,
    current_user: Annotated[User, Depends(require_fresh_mfa(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    if not payload.confirmed:
        raise SafetyViolationError(
            "Clearing a live safety-incident lock requires confirmed=true.",
            code="CONFIRMATION_REQUIRED",
        )
    from app.strategies.scaling_ladder import clear_safety_incident_review

    return await clear_safety_incident_review(
        db,
        user_id=current_user.id,
        actor_user_id=current_user.id,
        resolution_notes=payload.resolution_notes,
    )


@router.get("/cockpit")
async def get_risk_cockpit(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Single-screen Risk Cockpit: portfolio Greeks, crash stress, margin trajectory, ladders & MFA switches."""
    settings = get_settings()
    user_id = current_user.id
    profile = await get_or_create_risk_profile(db, user_id)
    risk_state = await compute_live_risk_state(
        db,
        broker=get_broker_adapter(),
        user_id=user_id,
        execution_mode=settings.trading_mode.value,
        profile=profile,
    )
    stress = evaluate_portfolio_stress_panel(
        net_delta=risk_state.net_delta,
        net_gamma=risk_state.net_gamma,
        net_vega=risk_state.net_vega,
        net_theta_per_day=risk_state.net_theta,
        spot_ref_price=risk_state.spot_ref_price,
        open_risk_at_sl_inr=float(risk_state.open_remaining_max_loss_inr),
        broker_equity_inr=risk_state.broker_equity_inr,
    )
    dd_raw = compute_drawdown_ladder_state(
        current_equity_inr=risk_state.broker_equity_inr,
        peak_equity_inr=profile.peak_equity_inr,
        peak_drawdown_halved=bool(profile.peak_drawdown_halved),
        daily_pnl_inr=risk_state.today_realized_pnl_inr + risk_state.today_unrealized_pnl_inr,
        weekly_pnl_inr=risk_state.weekly_realized_pnl_inr + risk_state.today_unrealized_pnl_inr,
    )
    dd_tier = (
        "HALTED"
        if dd_raw["trading_halted"]
        else ("HALF_SIZE_ACTIVE" if dd_raw["size_multiplier"] < Decimal("1.00") else "NORMAL_1X")
    )
    drawdown = {
        "current_tier": dd_tier,
        "size_multiplier": str(dd_raw["size_multiplier"]),
        "reason": "; ".join(dd_raw["reasons"]) if dd_raw["reasons"] else "WITHIN_NORMAL_LIMITS",
        "day_drawdown_pct": float(dd_raw["daily_pnl_pct"]),
        "week_drawdown_pct": float(dd_raw["weekly_pnl_pct"]),
        "peak_drawdown_pct": float(dd_raw["peak_drawdown_pct"]),
    }
    scaling_ladders = await list_strategy_scaling_ladders(db, user_id=user_id)
    used_margin = risk_state.open_exposure_inr.quantize(Decimal("0.01"))
    eq_f = max(1.0, float(risk_state.broker_equity_inr))
    snap_rows = list(
        (
            await db.scalars(
                select(DailyRiskSnapshot)
                .where(DailyRiskSnapshot.user_id == user_id)
                .order_by(desc(DailyRiskSnapshot.trading_date))
                .limit(14)
            )
        ).all()
    )
    margin_trajectory = [
        {
            "trade_date": s.trading_date.isoformat(),
            "open_exposure_inr": str(used_margin),
            "daily_realized_pnl_inr": str(s.realized_pnl_inr),
            "open_positions_count": len(risk_state.open_risk_items),
            "utilization_pct": round((float(used_margin) / eq_f) * 100.0, 2),
        }
        for s in reversed(snap_rows)
    ]
    return {
        "execution_mode": settings.trading_mode.value,
        "kill_switch_active": bool(profile.kill_switch_active),
        "live_safety_review_required": bool(getattr(profile, "live_safety_review_required", False)),
        "live_safety_incident_reason": getattr(profile, "live_safety_incident_reason", None),
        "broker_equity_inr": str(risk_state.broker_equity_inr),
        "available_margin_inr": str(risk_state.available_funds_inr),
        "used_margin_inr": str(used_margin),
        "margin_utilization_pct": round((float(used_margin) / eq_f) * 100.0, 2),
        "today_pnl_inr": str(
            (risk_state.today_realized_pnl_inr + risk_state.today_unrealized_pnl_inr).quantize(Decimal("0.01"))
        ),
        "portfolio_greeks": {
            "net_delta": round(risk_state.net_delta, 4),
            "net_gamma": round(risk_state.net_gamma, 6),
            "net_vega": round(risk_state.net_vega, 4),
            "net_theta": round(risk_state.net_theta, 4),
            "spot_ref_price": round(risk_state.spot_ref_price, 2),
        },
        "portfolio_stress": stress,
        "drawdown_ladder": drawdown,
        "scaling_ladders": scaling_ladders,
        "margin_trajectory": margin_trajectory,
        "mfa_controls": {
            "kill_switch_deactivate_requires_mfa": True,
            "safety_review_clear_requires_mfa": True,
            "proposal_approval_requires_mfa": True,
            "proposal_rejection_requires_mfa": True,
        },
    }


@router.get("/phase6-governance")
async def get_phase6_governance(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await evaluate_phase6_governance_report(db, user_id=current_user.id)


@router.get("/event-decisions")
async def get_event_engine_decisions(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
    strategy_code: str | None = Query(default=None),
    is_short_vol: bool = Query(default=False),
) -> dict[str, Any]:
    return await evaluate_event_engine_decisions(
        db,
        underlying_name=symbol,
        strategy_code=strategy_code,
        is_short_vol=is_short_vol,
        user_id=current_user.id,
        log_decisions=False,
    )
