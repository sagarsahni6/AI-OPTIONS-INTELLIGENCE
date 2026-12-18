from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_fresh_mfa, require_roles, verify_fresh_mfa_step_up
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole, get_settings
from app.core.exceptions import SafetyViolationError
from app.core.time_utils import IST, utc_now
from app.database.session import get_db_session
from app.models.paper import PaperAccount
from app.models.risk import DailyRiskSnapshot, RiskEvent
from app.models.user import User
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import (
    activate_kill_switch,
    count_open_baskets,
    deactivate_kill_switch,
    get_or_create_risk_profile,
)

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


class KillSwitchActionRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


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

    await db.commit()
    return {
        "capital_inr": str(profile.capital_inr.quantize(Decimal("0.01"))),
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
    }


@router.get("/limits")
async def get_risk_limits(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    profile = await get_or_create_risk_profile(db, current_user.id)
    await db.commit()
    return {
        "capital_inr": str(profile.capital_inr.quantize(Decimal("0.01"))),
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
    if payload.risk_per_trade_pct > payload.max_risk_per_trade_pct:
        raise SafetyViolationError("risk_per_trade_pct cannot exceed max_risk_per_trade_pct")

    profile = await get_or_create_risk_profile(db, current_user.id)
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
    old_capital = profile.capital_inr
    profile.capital_inr = payload.capital_inr
    profile.risk_per_trade_pct = payload.risk_per_trade_pct
    profile.max_risk_per_trade_pct = payload.max_risk_per_trade_pct
    if payload.scalping_risk_pct is not None:
        profile.scalping_risk_pct = min(payload.scalping_risk_pct, payload.max_risk_per_trade_pct)
    if payload.intraday_risk_pct is not None:
        profile.intraday_risk_pct = min(payload.intraday_risk_pct, payload.max_risk_per_trade_pct)
    if payload.swing_risk_pct is not None:
        profile.swing_risk_pct = min(payload.swing_risk_pct, payload.max_risk_per_trade_pct)
    profile.daily_loss_limit_pct = payload.daily_loss_limit_pct
    profile.weekly_loss_limit_pct = payload.weekly_loss_limit_pct
    profile.max_simultaneous_positions = payload.max_simultaneous_positions
    profile.consecutive_loss_pause_count = payload.consecutive_loss_pause_count
    profile.max_open_exposure_pct = payload.max_open_exposure_pct
    profile.max_bid_ask_spread_pct = payload.max_bid_ask_spread_pct
    profile.allow_naked_short = payload.allow_naked_short
    profile.allow_averaging_losers = payload.allow_averaging_losers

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
            event_type="RISK_LIMITS_UPDATED",
            severity="INFO",
            message="User updated risk profile limits with confirmation",
            metadata_payload=payload.model_dump(mode="json"),
            occurred_at=utc_now(),
        )
    )
    await record_audit_log(
        db,
        action="RISK_LIMITS_UPDATED",
        resource_type="risk_profile",
        actor_user_id=current_user.id,
        resource_id=str(profile.id),
        details=payload.model_dump(mode="json"),
    )
    await db.commit()
    return await get_risk_limits(current_user, db)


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
