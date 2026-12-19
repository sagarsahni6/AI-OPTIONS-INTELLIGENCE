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
from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.api.v1.backtests import _resolve_backtest_dataset
from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_roles
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.core.exceptions import NotFoundError, SafetyViolationError
from app.core.time_utils import utc_now
from app.database.session import get_db_session
from app.greeks.bsm import bsm_price_and_greeks
from app.models.strategy import StrategyCandidate, StrategyTemplate, StrategyVersion
from app.models.trading import TradeSignal
from app.models.user import User
from app.notifications.scanner import notify_from_strategy_candidates
from app.risk.kill_switch import get_or_create_risk_profile
from app.shadow.calibration import train_and_persist_calibrator
from app.shadow.service import list_shadow_candidates, shadow_summary
from app.shadow.service import record_generated_candidates as shadow_record_candidates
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
from app.strategies.stock_fno_scanner import scan_stock_fno_momentum
from app.strategies.zero_dte import build_tuesday_zero_dte_playbook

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


class SimulateLegInput(BaseModel):
    option_type: str = Field(pattern=r"^(CE|PE)$")
    side: str = Field(pattern=r"^(BUY|SELL)$")
    strike: Decimal = Field(gt=Decimal("0"))
    premium: Decimal = Field(ge=Decimal("0.05"))
    quantity: int = Field(ge=1, le=50000)
    iv_pct: float = Field(default=16.0, ge=2.0, le=200.0)
    dte_days: int = Field(default=7, ge=0, le=365)


class SimulatePayoffRequest(BaseModel):
    underlying: str = Field(default="NIFTY", min_length=1, max_length=64)
    spot_price: Decimal = Field(gt=Decimal("0"))
    spot_shock_pct: float = Field(default=0.0, ge=-25.0, le=25.0)
    iv_shock_pts: float = Field(default=0.0, ge=-50.0, le=50.0)
    days_forward: int = Field(default=0, ge=0, le=90)
    estimated_charges_inr: Decimal = Field(default=Decimal("50.00"), ge=Decimal("0"))
    legs: list[SimulateLegInput] = Field(min_length=1, max_length=8)


class SendToShadowRequest(BaseModel):
    strategy_code: str = Field(default="IRON_CONDOR", min_length=2, max_length=64)
    underlying: str = Field(default="NIFTY", min_length=1, max_length=64)
    direction: str = Field(default="NEUTRAL", max_length=16)
    legs: list[dict[str, Any]] = Field(default_factory=list)
    notes: str | None = Field(default=None, max_length=500)
    confirmed: bool = False


@router.get("/tuesday-0dte")
async def get_tuesday_zero_dte_playbook(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
    structure: str = Query(default="IRON_FLY"),
) -> dict[str, Any]:
    return await build_tuesday_zero_dte_playbook(
        db,
        get_broker_adapter(),
        underlying=symbol,
        user_id=current_user.id,
        structure_preference=structure,
    )


@router.get("/stock-fno-scan")
async def run_stock_fno_momentum_scan(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbols: str | None = Query(default=None),
    limit: int = Query(default=8, ge=1, le=20),
) -> dict[str, Any]:
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
    return await scan_stock_fno_momentum(
        db,
        get_broker_adapter(),
        user_id=current_user.id,
        symbols=sym_list,
        limit=limit,
    )


@router.post("/simulate-payoff")
async def simulate_strategy_payoff_and_greeks(
    payload: SimulatePayoffRequest,
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    specs = [
        OptionLegSpec(
            option_type=lg.option_type,
            side=lg.side,
            strike=lg.strike,
            premium=lg.premium,
            quantity=lg.quantity,
        )
        for lg in payload.legs
    ]
    summary = analyze_strategy_payoff(specs, estimated_charges_inr=payload.estimated_charges_inr)
    spot_f = float(payload.spot_price)
    shocked_spot = max(1.0, spot_f * (1.0 + payload.spot_shock_pct / 100.0))

    total_delta = 0.0
    total_gamma = 0.0
    total_theta = 0.0
    total_vega = 0.0
    shocked_mtm = -float(payload.estimated_charges_inr)
    leg_breakdown: list[dict[str, Any]] = []

    for lg in payload.legs:
        sign = 1.0 if lg.side == "BUY" else -1.0
        rem_days = max(0.05, float(lg.dte_days - payload.days_forward))
        t_yrs = rem_days / 365.0
        eff_vol = max(0.02, (lg.iv_pct + payload.iv_shock_pts) / 100.0)
        theo, d, g, th, vg, _ = bsm_price_and_greeks(
            spot=shocked_spot,
            strike=float(lg.strike),
            t_years=t_yrs,
            volatility=eff_vol,
            option_type=lg.option_type,
        )
        q = float(lg.quantity)
        leg_pnl = (theo - float(lg.premium)) * q * sign
        shocked_mtm += leg_pnl
        total_delta += d * q * sign
        total_gamma += g * q * sign
        total_theta += th * q * sign
        total_vega += vg * q * sign
        leg_breakdown.append(
            {
                "option_type": lg.option_type,
                "side": lg.side,
                "strike": str(lg.strike),
                "quantity": lg.quantity,
                "shocked_theoretical_price": round(theo, 2),
                "delta": round(d * q * sign, 4),
                "gamma": round(g * q * sign, 6),
                "theta_per_day": round(th * q * sign, 2),
                "vega_per_1pct": round(vg * q * sign, 2),
            }
        )

    strikes_f = sorted({float(lg.strike) for lg in payload.legs})
    center = (sum(strikes_f) / len(strikes_f)) if strikes_f else spot_f
    lo = max(1.0, min(center, spot_f) * 0.93)
    hi = max(center, spot_f) * 1.07
    step = (hi - lo) / 14.0
    payoff_curve: list[dict[str, Any]] = []
    for i in range(15):
        s_pt = round(lo + i * step, 2)
        exp_pnl = -float(summary.net_debit_or_credit_inr) - float(payload.estimated_charges_inr)
        sim_pnl = -float(payload.estimated_charges_inr)
        for lg in payload.legs:
            sign = 1.0 if lg.side == "BUY" else -1.0
            k_f = float(lg.strike)
            intr = max(0.0, s_pt - k_f) if lg.option_type == "CE" else max(0.0, k_f - s_pt)
            exp_pnl += intr * float(lg.quantity) * sign
            rem_days = max(0.05, float(lg.dte_days - payload.days_forward))
            eff_vol = max(0.02, (lg.iv_pct + payload.iv_shock_pts) / 100.0)
            theo_pt, *_ = bsm_price_and_greeks(
                spot=s_pt,
                strike=k_f,
                t_years=rem_days / 365.0,
                volatility=eff_vol,
                option_type=lg.option_type,
            )
            sim_pnl += (theo_pt - float(lg.premium)) * float(lg.quantity) * sign
        payoff_curve.append(
            {
                "spot": s_pt,
                "expiry_pnl_inr": round(exp_pnl, 2),
                "simulated_pnl_inr": round(sim_pnl, 2),
            }
        )

    return {
        "underlying_name": payload.underlying.strip().upper(),
        "shocked_spot": round(shocked_spot, 2),
        "net_debit_or_credit_inr": str(summary.net_debit_or_credit_inr),
        "max_profit_inr": str(summary.max_profit_inr) if summary.max_profit_inr is not None else None,
        "max_loss_inr": str(summary.max_loss_inr) if summary.max_loss_inr is not None else None,
        "is_defined_risk": summary.is_defined_risk,
        "breakevens": [str(b) for b in summary.breakevens],
        "reward_to_risk": str(summary.reward_to_risk) if summary.reward_to_risk is not None else None,
        "shocked_mtm_pnl_inr": round(shocked_mtm, 2),
        "portfolio_greeks": {
            "delta": round(total_delta, 4),
            "gamma": round(total_gamma, 6),
            "theta_per_day_inr": round(total_theta, 2),
            "vega_per_1pct_inr": round(total_vega, 2),
        },
        "legs": leg_breakdown,
        "payoff_curve": payoff_curve,
    }


@router.post("/send-to-shadow")
async def send_strategy_lab_to_shadow(
    payload: SendToShadowRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Queue a Strategy Lab design into PAPER/SHADOW validation strictly without modifying Phase 3/5 live gates."""
    if not payload.confirmed:
        raise SafetyViolationError(
            "Sending a Strategy Lab build to shadow mode requires confirmed=true",
            code="CONFIRMATION_REQUIRED",
        )
    versions = await sync_strategy_catalog(db)
    code = payload.strategy_code.strip().upper()
    ver: StrategyVersion = versions.get(code) or versions.get("IRON_CONDOR") or next(iter(versions.values()))
    cand = StrategyCandidate(
        strategy_version_id=ver.id,
        underlying_name=payload.underlying.strip().upper(),
        direction=payload.direction.strip().upper()[:16] or "NEUTRAL",
        quality_score=Decimal("0.00"),
        status="SHADOW_QUEUED",
        legs_spec=list(payload.legs),
        score_breakdown={
            "source": "STRATEGY_LAB_WHAT_IF",
            "requested_strategy_code": code,
            "execution_mode": "SHADOW",
            "notes": payload.notes,
        },
    )
    db.add(cand)
    await db.flush()
    await record_audit_log(
        db,
        action="STRATEGY_LAB_SENT_TO_SHADOW",
        resource_type="strategy_candidate",
        actor_user_id=current_user.id,
        resource_id=str(cand.id),
        details={
            "strategy_code": code,
            "strategy_version_id": str(ver.id),
            "underlying_name": cand.underlying_name,
            "execution_mode": "SHADOW",
            "is_live_eligible": bool(ver.live_eligible),
        },
    )
    await db.commit()
    return {
        "candidate_id": str(cand.id),
        "strategy_code": code,
        "underlying_name": cand.underlying_name,
        "status": "SHADOW_QUEUED",
        "execution_mode": "SHADOW",
        "is_live_eligible": False,
        "promotion_gates_unchanged": True,
    }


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
    out = await engine.generate_candidates(
        db, underlying=payload.underlying, timeframe=payload.timeframe, user_id=current_user.id
    )
    # Shadow ledger: record every generated candidate for counterfactual
    # settlement (read-only analytics; never blocks generation).
    await shadow_record_candidates(db, out, source="LIVE_GENERATION", user_id=current_user.id)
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


@router.get("/shadow/summary")
async def get_shadow_ledger_summary(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Counterfactual shadow-ledger analytics: expectancy, veto quality, calibration."""
    return await shadow_summary(db)


@router.get("/shadow/candidates")
async def get_shadow_ledger_candidates(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    decision: str | None = Query(default=None),
    status: str | None = Query(default=None),
    strategy_code: str | None = Query(default=None),
    underlying: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Paginated shadow-ledger drill-down (caller's rows + unowned system rows)."""
    return await list_shadow_candidates(
        db,
        user_id=current_user.id,
        decision=decision,
        status=status,
        strategy_code=strategy_code,
        underlying=underlying,
        limit=limit,
        offset=offset,
    )


@router.post("/shadow/calibrate")
async def train_shadow_calibrator(
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Train the probability calibrator on settled ledger outcomes.

    Activates only with >= 200 settled outcomes and positive held-out Brier
    skill; otherwise the persisted state stays inactive and
    ``calibrated_probability`` keeps returning None.
    """
    state = await train_and_persist_calibrator(db)
    await db.commit()
    if state is None:
        return {"trained": False, "reason": "INSUFFICIENT_SETTLED_OUTCOMES"}
    return {
        "trained": True,
        "method": state["method"],
        "active": state["active"],
        "n_train": state["n_train"],
        "n_holdout": state["n_holdout"],
        "brier": state["brier"],
        "base_rate_brier": state["base_rate_brier"],
        "brier_skill": state["brier_skill"],
        "gate_notes": state["gate_notes"],
        "trained_at": state["trained_at"],
    }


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
        max_loss_raw = sig_payload.get("max_loss_per_lot_inr") or (r.score_breakdown or {}).get("max_loss_per_lot_inr")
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
