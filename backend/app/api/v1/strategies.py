from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.learning import compute_learning_scoreboard
from app.api.v1.backtests import _resolve_backtest_dataset
from app.auth.dependencies import get_current_user, require_roles
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.core.exceptions import NotFoundError
from app.core.time_utils import utc_now
from app.database.session import get_db_session
from app.models.strategy import StrategyCandidate, StrategyTemplate, StrategyVersion
from app.models.trading import TradeSignal
from app.models.user import User
from app.notifications.scanner import notify_from_strategy_candidates
from app.risk.kill_switch import get_or_create_risk_profile
from app.strategies.engine import StrategyEngine, evaluate_budget_fit
from app.strategies.promotion import (
    list_strategy_shadow_statuses,
    promote_strategy_to_live,
)
from app.strategies.registry import sync_strategy_catalog
from app.strategies.scaling_ladder import (
    advance_strategy_scaling_stage,
    evaluate_strategy_scaling_ladder,
    list_strategy_scaling_ladders,
)

router = APIRouter(prefix="/strategies", tags=["Strategies"])


class GenerateStrategyRequest(BaseModel):
    underlying: str = Field(default="NIFTY", min_length=1, max_length=64)
    timeframe: str = Field(default="5m")


class StrategyBacktestRequest(BaseModel):
    underlying_name: str = Field(default="NIFTY")
    start_date: date = Field(default=date(2026, 11, 2))
    end_date: date = Field(default=date(2026, 11, 13))
    initial_capital_inr: Decimal = Field(default=Decimal("50000.00"), gt=Decimal("0"))
    stop_loss_pct: Decimal = Field(default=Decimal("0.25"), gt=Decimal("0"), lt=Decimal("1"))
    target_pct: Decimal = Field(default=Decimal("0.50"), gt=Decimal("0"), lt=Decimal("5"))
    slippage_bps: Decimal = Field(default=Decimal("15.0"), ge=Decimal("0"))
    trailing_sl_pct: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    data_source_mode: str = Field(default="RECORDED_HISTORY", pattern=r"^(RECORDED_HISTORY|SYNTHETIC|CSV|AUTO)$")
    allow_synthetic: bool = False
    dataset_id: uuid.UUID | None = None


class ScaleUpStrategyRequest(BaseModel):
    target_lots: int | None = Field(default=None, ge=1, le=50)
    confirmed: bool = True


@router.get("/attribution")
async def get_strategy_attribution(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    lookback_days: int = Query(default=45, ge=1, le=365),
) -> dict[str, Any]:
    return await compute_learning_scoreboard(db, lookback_days=lookback_days)


@router.get("/shadow-status")
async def get_strategies_shadow_status(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    return await list_strategy_shadow_statuses(db, underlying_name=underlying)


@router.get("/scaling-ladder")
async def get_strategies_scaling_ladder(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    return await list_strategy_scaling_ladders(db, user_id=current_user.id)


@router.get("/{strategy_code}/ladder")
async def get_strategy_scaling_ladder(
    strategy_code: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    target_lots: int | None = Query(default=None, ge=1, le=50),
) -> dict[str, Any]:
    return await evaluate_strategy_scaling_ladder(
        db,
        strategy_code=strategy_code,
        user_id=current_user.id,
        target_lots=target_lots,
    )


@router.post("/{strategy_code}/scale-up")
async def scale_up_strategy_route(
    strategy_code: str,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: ScaleUpStrategyRequest | None = None,
) -> dict[str, Any]:
    req = payload or ScaleUpStrategyRequest()
    if not req.confirmed:
        from app.core.exceptions import SafetyViolationError

        raise SafetyViolationError("Strategy scale-up requires confirmed=true", code="CONFIRMATION_REQUIRED")
    return await advance_strategy_scaling_stage(
        db,
        strategy_code=strategy_code,
        user_id=current_user.id,
        actor_user_id=current_user.id,
        target_lots=req.target_lots,
    )


@router.post("/{strategy_code}/promote")
async def promote_strategy_route(
    strategy_code: str,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str | None = Query(default=None),
) -> dict[str, Any]:
    return await promote_strategy_to_live(
        db,
        strategy_code=strategy_code,
        underlying_name=underlying,
        actor_user_id=current_user.id,
    )


@router.get("")
async def list_strategies(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    await sync_strategy_catalog(db)
    templates = (await db.scalars(select(StrategyTemplate).order_by(StrategyTemplate.strategy_code))).all()
    out: list[dict[str, Any]] = []
    for tpl in templates:
        ver = await db.scalar(
            select(StrategyVersion).where(StrategyVersion.template_id == tpl.id, StrategyVersion.is_active.is_(True))
        )
        out.append(
            {
                "id": str(tpl.id),
                "strategy_code": tpl.strategy_code,
                "name": tpl.name,
                "category": tpl.category,
                "trading_style": tpl.trading_style,
                "is_defined_risk": tpl.is_defined_risk,
                "is_enabled": tpl.is_enabled,
                "description": tpl.description,
                "active_version": ver.version if ver else "1.0.0",
                "lifecycle_mode": ver.lifecycle_mode if ver else "SHADOW",
                "live_eligible": bool(ver.live_eligible) if ver else False,
                "promoted_at": ver.promoted_at.isoformat() if (ver and ver.promoted_at) else None,
                "shadow_metrics": ver.shadow_metrics if ver else {},
                "scaling_stage": ver.scaling_stage if ver else "PAPER_SHADOW",
                "allowed_max_lots": int(ver.allowed_max_lots) if ver else 0,
                "stage_baseline_equity_inr": str(ver.stage_baseline_equity_inr) if ver else "0.00",
                "stage_entered_at": ver.stage_entered_at.isoformat() if (ver and ver.stage_entered_at) else None,
                "demoted_at": ver.demoted_at.isoformat() if (ver and ver.demoted_at) else None,
                "demotion_reason": ver.demotion_reason if ver else None,
                "eligible_regimes": ver.eligible_regimes if ver else [],
                "max_holding_minutes": ver.max_holding_minutes if ver else 120,
            }
        )
    return out


@router.post("/generate")
async def generate_strategies(
    payload: GenerateStrategyRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    engine = StrategyEngine(get_broker_adapter())
    out = await engine.generate_candidates(db, underlying=payload.underlying, timeframe=payload.timeframe)
    await notify_from_strategy_candidates(
        db,
        underlying=payload.underlying,
        regime=str(out.get("market_regime") or out.get("regime") or "WAIT"),
        candidates=list(out.get("candidates") or []),
        user_ids=[current_user.id],
        dedup_bucket=utc_now().strftime("%Y%m%d%H%M"),
        spot_price=str(out.get("spot_price") or "") or None,
    )
    await db.commit()
    return out


@router.get("/candidates")
async def list_candidates(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=25, ge=1, le=100),
    underlying: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    stmt = select(StrategyCandidate)
    if underlying:
        stmt = stmt.where(StrategyCandidate.underlying_name == underlying.strip().upper())
    rows = (
        await db.scalars(
            stmt.order_by(desc(StrategyCandidate.created_at), desc(StrategyCandidate.quality_score)).limit(limit)
        )
    ).all()
    if not rows:
        return []

    profile = await get_or_create_risk_profile(db, current_user.id)
    risk_pct = min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct)

    ver_ids = {r.strategy_version_id for r in rows}
    versions = (await db.scalars(select(StrategyVersion).where(StrategyVersion.id.in_(ver_ids)))).all()
    ver_by_id = {v.id: v for v in versions}
    tpl_ids = {v.template_id for v in versions}
    templates = (await db.scalars(select(StrategyTemplate).where(StrategyTemplate.id.in_(tpl_ids)))).all()
    tpl_by_id = {t.id: t for t in templates}

    cand_ids = [r.id for r in rows]
    signals = (
        await db.scalars(
            select(TradeSignal).where(TradeSignal.candidate_id.in_(cand_ids)).order_by(desc(TradeSignal.created_at))
        )
    ).all()
    sig_by_cand: dict[uuid.UUID, TradeSignal] = {}
    for sig in signals:
        if sig.candidate_id is not None and sig.candidate_id not in sig_by_cand:
            sig_by_cand[sig.candidate_id] = sig

    out: list[dict[str, Any]] = []
    for r in rows:
        ver = ver_by_id.get(r.strategy_version_id)
        tpl = tpl_by_id.get(ver.template_id) if ver is not None else None
        matched_sig = sig_by_cand.get(r.id)
        sig_payload = dict(matched_sig.signal_payload or {}) if matched_sig is not None else {}
        trading_style = str(sig_payload.get("trading_style") or (tpl.trading_style if tpl is not None else "INTRADAY"))
        max_loss_raw = sig_payload.get("max_loss_per_lot_inr") or (r.score_breakdown or {}).get(
            "max_loss_per_lot_inr"
        )
        margin_raw = sig_payload.get("estimated_margin_per_lot_inr") or (r.score_breakdown or {}).get(
            "estimated_margin_per_lot_inr"
        )
        cap_feasible, sizing_note, risk_budget_inr, max_exposure_inr = evaluate_budget_fit(
            capital_inr=profile.capital_inr,
            risk_pct=risk_pct,
            max_open_exposure_pct=profile.max_open_exposure_pct,
            max_loss_per_lot_inr=Decimal(str(max_loss_raw)) if max_loss_raw is not None else None,
            estimated_margin_per_lot_inr=Decimal(str(margin_raw)) if margin_raw is not None else None,
        )
        out.append(
            {
                "id": str(r.id),
                "strategy_version_id": str(r.strategy_version_id),
                "strategy_code": tpl.strategy_code if tpl is not None else sig_payload.get("strategy_code"),
                "strategy_name": tpl.name if tpl is not None else sig_payload.get("strategy_code"),
                "trading_style": trading_style,
                "holding_mode": "SWING" if trading_style.upper() == "SWING" else "INTRADAY",
                "underlying_name": r.underlying_name,
                "direction": r.direction,
                "quality_score": str(r.quality_score),
                "status": r.status,
                "signal_id": str(matched_sig.id) if matched_sig is not None else None,
                "proposed_entry_price": sig_payload.get("proposed_entry_price"),
                "stop_loss_price": sig_payload.get("stop_loss_price"),
                "target_price": sig_payload.get("target_price"),
                "max_loss_per_lot_inr": max_loss_raw,
                "estimated_margin_per_lot_inr": margin_raw,
                "reward_to_risk": sig_payload.get("reward_to_risk") or (r.score_breakdown or {}).get("reward_to_risk"),
                "capital_feasible": cap_feasible,
                "sizing_note": sizing_note,
                "risk_budget_inr": str(risk_budget_inr),
                "max_exposure_inr": str(max_exposure_inr),
                "invalidation_rules": sig_payload.get("invalidation_rules") or [],
                "legs_spec": r.legs_spec,
                "score_breakdown": r.score_breakdown,
                "created_at": r.created_at.isoformat(),
            }
        )
    return out


@router.get("/{strategy_id}")
async def get_strategy_detail(
    strategy_id: str,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    await sync_strategy_catalog(db)
    tpl = await db.scalar(select(StrategyTemplate).where(StrategyTemplate.strategy_code == strategy_id))
    if tpl is None:
        try:
            tpl = await db.scalar(select(StrategyTemplate).where(StrategyTemplate.id == uuid.UUID(strategy_id)))
        except ValueError:
            tpl = None
    if tpl is None:
        raise NotFoundError("Strategy", strategy_id)
    versions = (await db.scalars(select(StrategyVersion).where(StrategyVersion.template_id == tpl.id))).all()
    return {
        "id": str(tpl.id),
        "strategy_code": tpl.strategy_code,
        "name": tpl.name,
        "category": tpl.category,
        "trading_style": tpl.trading_style,
        "is_defined_risk": tpl.is_defined_risk,
        "description": tpl.description,
        "versions": [
            {
                "id": str(v.id),
                "version": v.version,
                "eligible_regimes": v.eligible_regimes,
                "required_indicators": v.required_indicators,
                "entry_rules": v.entry_rules,
                "exit_rules": v.exit_rules,
                "invalidation_rules": v.invalidation_rules,
                "max_holding_minutes": v.max_holding_minutes,
            }
            for v in versions
        ],
    }


@router.post("/{strategy_id}/backtest")
async def trigger_strategy_backtest(
    strategy_id: str,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: StrategyBacktestRequest | None = None,
) -> dict[str, Any]:
    detail = await get_strategy_detail(strategy_id, current_user, db)
    req = payload or StrategyBacktestRequest()
    dataset = await _resolve_backtest_dataset(
        db,
        underlying_name=req.underlying_name,
        start_date=req.start_date,
        end_date=req.end_date,
        data_source_mode=req.data_source_mode,
        allow_synthetic=req.allow_synthetic,
        dataset_id=req.dataset_id,
    )

    cfg = BacktestConfig(
        strategy_code=detail["strategy_code"],
        underlying_name=req.underlying_name.upper(),
        start_date=req.start_date,
        end_date=req.end_date,
        initial_capital_inr=req.initial_capital_inr,
        stop_loss_pct=req.stop_loss_pct,
        target_pct=req.target_pct,
        slippage_bps=req.slippage_bps,
        trailing_sl_pct=req.trailing_sl_pct,
    )
    res = await EventDrivenBacktester().run_and_persist(
        db,
        user_id=current_user.id,
        cfg=cfg,
        dataset=dataset,
        allow_synthetic=req.allow_synthetic,
    )
    return {"strategy_code": detail["strategy_code"], **res}
