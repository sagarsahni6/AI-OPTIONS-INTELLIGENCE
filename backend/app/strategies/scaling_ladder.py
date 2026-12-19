"""Phase 5 Scaling Ladder enforcement, automatic demotion, and safety-incident live lock."""

from __future__ import annotations

import math
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.core.config import TradingMode, apply_runtime_overrides, get_settings
from app.core.exceptions import NotFoundError, SafetyViolationError
from app.core.time_utils import to_utc, utc_now
from app.models.backtest import BacktestMetric, BacktestParameter, BacktestRun
from app.models.risk import RiskEvent, RiskProfile
from app.models.strategy import StrategyTemplate, StrategyVersion
from app.models.trading import TradeJournal
from app.models.user import SystemSetting
from app.notifications.service import NotificationService, NotificationType
from app.risk.kill_switch import get_or_create_risk_profile
from app.risk.profit_gates import (
    backtest_baseline_qualification,
    expectancy_divergence_pct,
    group_logical_journal_trades,
    normalize_backtest_expectancy,
)
from app.strategies.registry import STRATEGY_BY_CODE, sync_strategy_catalog

STAGE_PAPER_SHADOW = "PAPER_SHADOW"
STAGE_LIVE_MICRO = "LIVE_MICRO_1_LOT"
STAGE_LIVE_SMALL = "LIVE_SMALL_2_3_LOTS"
STAGE_LIVE_SCALE = "LIVE_SCALE"

STAGE_LABELS: dict[str, str] = {
    STAGE_PAPER_SHADOW: "Paper / Shadow (>=6w, >=50 trades, Exp>0, DD<8%)",
    STAGE_LIVE_MICRO: "Live Micro · 1 Lot (>=30 trades within 30% of Paper)",
    STAGE_LIVE_SMALL: "Live Small · 2–3 Lots (>=50 pos-exp trades + ₹1L/lot)",
    STAGE_LIVE_SCALE: "Live Scale · +1 Lot / ₹1L Equity (>=50 pos-exp trades/step)",
}

_notifier = NotificationService()


def _utc(dt: datetime | None) -> datetime | None:
    return to_utc(dt) if dt is not None else None


def compute_equity_curve_drawdown_pct(
    logical_trades: list[dict[str, Any]],
    *,
    baseline_capital_inr: Decimal,
) -> float:
    """Compute peak-to-trough percentage max drawdown over chronological logical trades."""
    if not logical_trades:
        return 0.0
    ordered = sorted(
        logical_trades,
        key=lambda tr: (
            _utc(tr.get("exit_ts")) or datetime.min.replace(tzinfo=to_utc(utc_now()).tzinfo),
            _utc(tr.get("entry_ts")) or datetime.min.replace(tzinfo=to_utc(utc_now()).tzinfo),
        ),
    )
    baseline = max(Decimal("50000.00"), baseline_capital_inr)
    equity = baseline
    peak = baseline
    max_dd = 0.0
    for tr in ordered:
        equity = (equity + tr["net_pnl_inr"]).quantize(Decimal("0.01"))
        if equity > peak:
            peak = equity
        if peak > Decimal("0"):
            dd_pct = float((peak - equity) / peak * Decimal("100"))
            if dd_pct > max_dd:
                max_dd = dd_pct
    return round(max_dd, 2)


def _summarize_logical_window(
    rows: list[TradeJournal],
    *,
    baseline_capital_inr: Decimal,
    since_utc: datetime | None = None,
) -> dict[str, Any]:
    logical = group_logical_journal_trades(rows)
    cutoff = _utc(since_utc)
    if cutoff is not None:
        logical = [
            tr
            for tr in logical
            if (_utc(tr.get("exit_ts")) or _utc(tr.get("entry_ts")) or cutoff) >= cutoff
        ]
    count = len(logical)
    if count == 0:
        return {
            "trades": 0,
            "days": 0,
            "net_pnl_inr": 0.0,
            "net_expectancy_inr": 0.0,
            "win_rate_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "avg_loss_inr": None,
        }
    total_pnl = sum((float(tr["net_pnl_inr"]) for tr in logical), 0.0)
    wins = sum(1 for tr in logical if tr["is_win"])
    ts_points: list[datetime] = []
    for tr in logical:
        e_ts = _utc(tr.get("entry_ts"))
        x_ts = _utc(tr.get("exit_ts"))
        if e_ts is not None:
            ts_points.append(e_ts)
        if x_ts is not None:
            ts_points.append(x_ts)
    days = max(0, (max(ts_points) - min(ts_points)).days) if len(ts_points) >= 2 else 0
    max_dd = compute_equity_curve_drawdown_pct(logical, baseline_capital_inr=baseline_capital_inr)
    losses = [abs(float(tr["net_pnl_inr"])) for tr in logical if float(tr["net_pnl_inr"]) < 0]
    return {
        "trades": count,
        "days": days,
        "net_pnl_inr": round(total_pnl, 2),
        "net_expectancy_inr": round(total_pnl / float(count), 2),
        "win_rate_pct": round((wins / float(count)) * 100.0, 2),
        "max_drawdown_pct": max_dd,
        "avg_loss_inr": round(sum(losses) / len(losses), 2) if losses else None,
    }


async def _get_active_strategy_version(
    db: AsyncSession,
    *,
    strategy_code: str,
) -> StrategyVersion | None:
    code = strategy_code.strip().upper()
    tpl = await db.scalar(select(StrategyTemplate).where(StrategyTemplate.strategy_code == code))
    if tpl is None:
        return None
    return await db.scalar(
        select(StrategyVersion).where(StrategyVersion.template_id == tpl.id, StrategyVersion.is_active.is_(True))
    )


async def trigger_safety_incident_live_lock(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    incident_code: str,
    reason: str,
    details: dict[str, Any] | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """Immediately disable live execution and lock live re-enable until manual review."""
    profile = await get_or_create_risk_profile(db, user_id)
    now = utc_now()
    composed_reason = f"{incident_code}: {reason}"[:500]
    already_locked = bool(profile.live_safety_review_required)
    profile.live_safety_review_required = True
    profile.live_safety_incident_reason = composed_reason
    profile.live_safety_incident_at = now

    apply_runtime_overrides(
        trading_mode=TradingMode.PAPER,
        live_execution_enabled=False,
    )
    mode_row = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == "runtime_execution_mode"))
    persisted_val = {
        "trading_mode": TradingMode.PAPER.value,
        "broker_adapter": "mock",
        "live_execution_enabled": False,
        "safety_lock_reason": composed_reason,
    }
    if mode_row is None:
        db.add(
            SystemSetting(
                setting_key="runtime_execution_mode",
                setting_value=persisted_val,
                description="Active execution mode and broker adapter configuration",
                updated_by=user_id,
                last_changed_at=now,
            )
        )
    else:
        mode_row.setting_value = {**(mode_row.setting_value or {}), **persisted_val}
        mode_row.updated_by = user_id
        mode_row.last_changed_at = now

    db.add(
        RiskEvent(
            user_id=user_id,
            event_type="SAFETY_INCIDENT_LIVE_LOCK",
            severity="CRITICAL",
            message=f"Live execution turned OFF pending manual review: {composed_reason}",
            metadata_payload={"incident_code": incident_code, **(details or {})},
            occurred_at=now,
        )
    )
    await record_audit_log(
        db,
        action="SAFETY_INCIDENT_LIVE_OFF",
        resource_type="risk_profile",
        actor_user_id=user_id,
        resource_id=str(profile.id),
        details={"incident_code": incident_code, "reason": reason, **(details or {})},
    )
    if not already_locked:
        await _notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.DAILY_RISK_LOCKOUT,
            severity="CRITICAL",
            title=f"Safety Incident: Live Disabled ({incident_code})",
            message=f"{composed_reason}. Live trading is OFF until manual safety review is cleared.",
            dedup_key=f"safety-lock-{incident_code}-{now.strftime('%Y%m%d%H%M')}",
        )
    if commit:
        await db.commit()
    return {
        "live_safety_review_required": True,
        "live_safety_incident_reason": profile.live_safety_incident_reason,
        "live_safety_incident_at": now.isoformat(),
    }


async def clear_safety_incident_review(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    resolution_notes: str,
) -> dict[str, Any]:
    """Clear the manual safety-review lock after MFA step-up; keeps live trading OFF until explicit mode switch."""
    note = resolution_notes.strip()
    if len(note) < 5:
        raise SafetyViolationError(
            "Manual safety review requires resolution_notes of at least 5 characters.",
            code="RESOLUTION_NOTES_REQUIRED",
        )
    profile = await get_or_create_risk_profile(db, user_id)
    prev_reason = profile.live_safety_incident_reason
    now = utc_now()
    profile.live_safety_review_required = False
    profile.live_safety_reviewed_at = now

    db.add(
        RiskEvent(
            user_id=user_id,
            event_type="SAFETY_REVIEW_CLEARED",
            severity="INFO",
            message=f"Manual safety review cleared: {note}",
            metadata_payload={"previous_incident": prev_reason, "resolution_notes": note},
            occurred_at=now,
        )
    )
    await record_audit_log(
        db,
        action="SAFETY_REVIEW_CLEARED",
        resource_type="risk_profile",
        actor_user_id=actor_user_id,
        resource_id=str(profile.id),
        details={"previous_incident": prev_reason, "resolution_notes": note},
    )
    await db.commit()
    return {
        "live_safety_review_required": False,
        "previous_incident_reason": prev_reason,
        "live_safety_reviewed_at": now.isoformat(),
        "resolution_notes": note,
        "trading_mode": get_settings().trading_mode.value,
        "live_execution_enabled": bool(get_settings().live_execution_enabled),
    }


async def evaluate_and_apply_auto_demotion(
    db: AsyncSession,
    *,
    strategy_code: str,
    user_id: uuid.UUID | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """Automatically demote a live strategy back to SHADOW when rolling 30 live trades have negative expectancy."""
    settings = get_settings()
    code = strategy_code.strip().upper()
    window = max(5, int(settings.ladder_demotion_window_trades))

    stmt = select(TradeJournal).where(
        TradeJournal.strategy_code == code,
        TradeJournal.execution_mode == "LIVE",
        TradeJournal.outcome_status.in_(["WIN", "LOSS", "BREAKEVEN"]),
    )
    if user_id is not None:
        stmt = stmt.where(TradeJournal.user_id == user_id)
    live_rows = list((await db.scalars(stmt.order_by(TradeJournal.exit_ts.asc(), TradeJournal.created_at.asc()))).all())
    logical_live = group_logical_journal_trades(live_rows)
    logical_live.sort(
        key=lambda tr: _utc(tr.get("exit_ts")) or _utc(tr.get("entry_ts")) or utc_now(),
        reverse=True,
    )
    recent = logical_live[:window]
    trailing_count = len(recent)
    trailing_exp = (
        round(sum((float(tr["net_pnl_inr"]) for tr in recent), 0.0) / float(trailing_count), 2)
        if trailing_count > 0
        else None
    )

    ver = await _get_active_strategy_version(db, strategy_code=code)
    demoted_now = False
    reason: str | None = ver.demotion_reason if ver is not None else None

    if trailing_count >= window and trailing_exp is not None and trailing_exp < 0.0:
        reason = f"TRAILING_{window}_LIVE_EXPECTANCY_NEGATIVE ({trailing_exp:.2f} INR < 0)"
        if ver is not None and (
            ver.live_eligible
            or ver.scaling_stage != STAGE_PAPER_SHADOW
            or ver.allowed_max_lots > 0
            or ver.lifecycle_mode != "SHADOW"
        ):
            now = utc_now()
            ver.lifecycle_mode = "SHADOW"
            ver.live_eligible = False
            ver.scaling_stage = STAGE_PAPER_SHADOW
            ver.allowed_max_lots = 0
            ver.demoted_at = now
            ver.demotion_reason = reason
            ver.stage_entered_at = now
            demoted_now = True

            db.add(
                RiskEvent(
                    user_id=user_id,
                    event_type="STRATEGY_AUTO_DEMOTED",
                    severity="CRITICAL",
                    message=f"{code} auto-demoted to SHADOW: {reason}",
                    metadata_payload={
                        "strategy_code": code,
                        "trailing_trades": trailing_count,
                        "trailing_expectancy_inr": trailing_exp,
                    },
                    occurred_at=now,
                )
            )
            await record_audit_log(
                db,
                action="STRATEGY_AUTO_DEMOTED",
                resource_type="strategy_version",
                actor_user_id=user_id,
                resource_id=str(ver.id),
                details={
                    "strategy_code": code,
                    "trailing_trades": trailing_count,
                    "trailing_expectancy_inr": trailing_exp,
                    "reason": reason,
                },
            )
            if user_id is not None:
                await _notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.DAILY_RISK_LOCKOUT,
                    severity="CRITICAL",
                    title=f"Strategy Auto-Demoted to Shadow: {code}",
                    message=reason,
                    dedup_key=f"demote-{code}-{now.strftime('%Y%m%d%H%M')}",
                )
            if commit:
                await db.commit()

    return {
        "strategy_code": code,
        "demotion_window_trades": window,
        "trailing_live_trades": trailing_count,
        "trailing_live_expectancy_inr": trailing_exp,
        "demoted_now": demoted_now,
        "is_demoted": bool(ver is not None and ver.demoted_at is not None and ver.scaling_stage == STAGE_PAPER_SHADOW),
        "demotion_reason": reason,
    }


async def evaluate_strategy_scaling_ladder(
    db: AsyncSession,
    *,
    strategy_code: str,
    user_id: uuid.UUID | None = None,
    current_equity_inr: Decimal | None = None,
    target_lots: int | None = None,
    apply_auto_demotion: bool = True,
) -> dict[str, Any]:
    """Compute current scaling stage, gate progress, demotion state, and transition blockers."""
    settings = get_settings()
    code = strategy_code.strip().upper()
    versions = await sync_strategy_catalog(db)
    ver = versions.get(code)
    if ver is None:
        raise NotFoundError("Strategy", code)

    demotion_info = (
        await evaluate_and_apply_auto_demotion(db, strategy_code=code, user_id=user_id, commit=True)
        if apply_auto_demotion
        else {
            "demotion_window_trades": settings.ladder_demotion_window_trades,
            "trailing_live_trades": 0,
            "trailing_live_expectancy_inr": None,
            "demoted_now": False,
            "is_demoted": bool(ver.demoted_at is not None and ver.scaling_stage == STAGE_PAPER_SHADOW),
            "demotion_reason": ver.demotion_reason,
        }
    )

    profile: RiskProfile | None = None
    if user_id is not None:
        profile = await get_or_create_risk_profile(db, user_id)
    baseline_cap = (
        profile.capital_inr if profile is not None else settings.initial_capital_inr
    )
    eff_equity = current_equity_inr if current_equity_inr is not None else baseline_cap

    # Query PAPER and LIVE TradeJournal entries
    paper_stmt = select(TradeJournal).where(
        TradeJournal.strategy_code == code,
        TradeJournal.execution_mode == "PAPER",
        TradeJournal.outcome_status.in_(["WIN", "LOSS", "BREAKEVEN"]),
    )
    live_stmt = select(TradeJournal).where(
        TradeJournal.strategy_code == code,
        TradeJournal.execution_mode == "LIVE",
        TradeJournal.outcome_status.in_(["WIN", "LOSS", "BREAKEVEN"]),
    )
    if user_id is not None:
        paper_stmt = paper_stmt.where(TradeJournal.user_id == user_id)
        live_stmt = live_stmt.where(TradeJournal.user_id == user_id)

    paper_rows = list((await db.scalars(paper_stmt.order_by(TradeJournal.created_at.asc()))).all())
    live_rows = list((await db.scalars(live_stmt.order_by(TradeJournal.created_at.asc()))).all())

    paper_summary = _summarize_logical_window(
        paper_rows,
        baseline_capital_inr=baseline_cap,
        since_utc=ver.demoted_at,
    )
    stage_since = ver.stage_entered_at or ver.promoted_at
    live_stage_summary = _summarize_logical_window(
        live_rows,
        baseline_capital_inr=eff_equity,
        since_utc=stage_since,
    )

    # Check latest non-synthetic backtest if present (diagnostic divergence telemetry)
    bt_runs = list(
        (
            await db.scalars(
                select(BacktestRun)
                .where(BacktestRun.status == "COMPLETED", BacktestRun.is_synthetic.is_(False))
                .order_by(desc(BacktestRun.completed_at))
                .limit(20)
            )
        ).all()
    )
    # Qualified baseline only (H12): recorded, OOS basis, >=30 OOS trades,
    # normalized per lot with a per-unit-max-loss basis for divergence.
    bt_expectancy: float | None = None
    bt_basis_per_lot: float | None = None
    bt_qualification = "NO_BACKTEST"
    for run in bt_runs:
        param = await db.scalar(select(BacktestParameter).where(BacktestParameter.backtest_run_id == run.id))
        if param and str((param.strategy_params or {}).get("strategy_code") or "").upper() == code:
            metric = await db.scalar(select(BacktestMetric).where(BacktestMetric.backtest_run_id == run.id))
            if metric is None:
                continue
            qualified, reason, _oos = backtest_baseline_qualification(
                is_synthetic=bool(run.is_synthetic),
                data_source=run.data_source,
                total_trades=int(metric.total_trades or 0),
                validation_config=param.validation_config or {},
            )
            bt_qualification = reason
            if not qualified:
                continue
            vc = param.validation_config or {}
            avg_lots = vc.get("avg_lots_per_trade")
            bt_expectancy = float(
                normalize_backtest_expectancy(
                    expectancy_per_trade_inr=metric.expectancy_inr,
                    avg_lots_per_trade=avg_lots,
                )
            )
            bt_ml = vc.get("avg_max_loss_per_lot_inr")
            if bt_ml:
                bt_basis_per_lot = float(bt_ml)
            elif metric.avg_loser_inr and float(metric.avg_loser_inr) > 0:
                lots_f = float(avg_lots) if avg_lots else 1.0
                bt_basis_per_lot = float(metric.avg_loser_inr) / max(lots_f, 1e-9)
            break

    current_stage = ver.scaling_stage or STAGE_PAPER_SHADOW
    current_lots = int(ver.allowed_max_lots or 0)
    if current_stage == STAGE_PAPER_SHADOW:
        current_lots = 0

    safety_locked = bool(profile.live_safety_review_required) if profile is not None else False
    safety_reason = profile.live_safety_incident_reason if profile is not None else None

    min_paper_days = int(settings.ladder_paper_min_days)
    min_paper_trades = int(settings.ladder_paper_min_trades)
    max_paper_dd = float(settings.ladder_paper_max_drawdown_pct)
    min_micro_trades = int(settings.ladder_micro_min_trades)
    max_micro_div_pct = float(settings.ladder_micro_max_divergence_pct)
    min_scale_trades = int(settings.ladder_scale_min_trades)
    equity_step = settings.ladder_scale_equity_step_inr

    blockers: list[str] = []
    if safety_locked:
        blockers.append("SAFETY_INCIDENT_MANUAL_REVIEW_REQUIRED")

    next_stage: str
    next_allowed_lots: int
    gate_progress: dict[str, Any] = {}

    if current_stage == STAGE_PAPER_SHADOW:
        next_stage = STAGE_LIVE_MICRO
        next_allowed_lots = 1
        if target_lots is not None and target_lots > 1:
            blockers.append("PAPER_MUST_ADVANCE_TO_1_LOT_MICRO_FIRST")
        if paper_summary["days"] < min_paper_days:
            blockers.append(f"PAPER_WINDOW_UNDER_{min_paper_days}_DAYS")
        if paper_summary["trades"] < min_paper_trades:
            blockers.append(f"PAPER_TRADES_UNDER_{min_paper_trades}")
        if paper_summary["net_expectancy_inr"] <= 0.0:
            blockers.append("NON_POSITIVE_PAPER_EXPECTANCY")
        if paper_summary["max_drawdown_pct"] >= max_paper_dd:
            blockers.append(f"PAPER_MAX_DRAWDOWN_GE_{int(max_paper_dd)}PCT")
        if bt_expectancy is not None and bt_expectancy > 0.0 and paper_summary["trades"] > 0:
            bt_div = expectancy_divergence_pct(
                shadow_expectancy_inr=float(paper_summary["net_expectancy_inr"]),
                shadow_avg_loss_inr=paper_summary.get("avg_loss_inr"),
                backtest_expectancy_inr=bt_expectancy,
                backtest_avg_loss_inr=bt_basis_per_lot,
            )
            if bt_div is None or bt_div >= max_micro_div_pct:
                blockers.append(f"PAPER_VS_BACKTEST_DIVERGENCE_GE_{int(max_micro_div_pct)}PCT")
        gate_progress = {
            "paper_days": {"current": paper_summary["days"], "required": min_paper_days},
            "paper_trades": {"current": paper_summary["trades"], "required": min_paper_trades},
            "paper_expectancy_inr": {"current": paper_summary["net_expectancy_inr"], "required_gt": 0.0},
            "paper_max_drawdown_pct": {"current": paper_summary["max_drawdown_pct"], "required_lt": max_paper_dd},
            "backtest_qualification": bt_qualification,
            "backtest_expectancy_per_lot_inr": round(bt_expectancy, 2) if bt_expectancy is not None else None,
        }

    elif current_stage == STAGE_LIVE_MICRO:
        desired = int(target_lots) if target_lots is not None else 2
        next_stage = STAGE_LIVE_SMALL
        next_allowed_lots = max(2, min(3, desired))
        if desired < 2 or desired > 3:
            blockers.append("LIVE_SMALL_STAGE_REQUIRES_2_TO_3_LOTS")

        live_exp = live_stage_summary["net_expectancy_inr"]
        paper_exp = paper_summary["net_expectancy_inr"]
        div_pct: float | None = None
        if live_stage_summary["trades"] > 0 and paper_exp > 0.0:
            # Per-unit-loss divergence (H12): live vs paper on
            # expectancy-per-unit-average-loss both sides.
            div_pct = expectancy_divergence_pct(
                shadow_expectancy_inr=float(live_exp),
                shadow_avg_loss_inr=live_stage_summary.get("avg_loss_inr"),
                backtest_expectancy_inr=float(paper_exp),
                backtest_avg_loss_inr=paper_summary.get("avg_loss_inr"),
            )

        if live_stage_summary["trades"] < min_micro_trades:
            blockers.append(f"MICRO_LIVE_TRADES_UNDER_{min_micro_trades}")
        if live_exp <= 0.0:
            blockers.append("NON_POSITIVE_MICRO_LIVE_EXPECTANCY")
        if paper_exp <= 0.0:
            blockers.append("MISSING_POSITIVE_PAPER_BASELINE_FOR_COMPARISON")
        elif div_pct is None or div_pct > max_micro_div_pct:
            blockers.append(f"LIVE_EXPECTANCY_DIVERGENCE_GT_{int(max_micro_div_pct)}PCT")

        gate_progress = {
            "micro_live_trades": {"current": live_stage_summary["trades"], "required": min_micro_trades},
            "micro_live_expectancy_inr": {"current": live_exp, "required_gt": 0.0},
            "paper_baseline_expectancy_inr": paper_exp,
            "divergence_pct": {"current": div_pct, "required_lte": max_micro_div_pct},
        }

    else:
        # LIVE_SMALL_2_3_LOTS (2-3 lots) or LIVE_SCALE (4+ lots):
        # Every +1 lot step requires >= 50 positive-expectancy trades at current size AND +₹1,00,000 equity growth.
        base_lots = max(2, current_lots)
        desired = int(target_lots) if target_lots is not None else (base_lots + 1)
        next_allowed_lots = base_lots + 1
        next_stage = STAGE_LIVE_SMALL if next_allowed_lots <= 3 else STAGE_LIVE_SCALE

        baseline_eq = (
            ver.stage_baseline_equity_inr
            if ver.stage_baseline_equity_inr > Decimal("0")
            else eff_equity
        )
        eq_growth = (eff_equity - baseline_eq).quantize(Decimal("0.01"))
        step_trades = live_stage_summary["trades"]
        step_exp = live_stage_summary["net_expectancy_inr"]

        if desired <= base_lots:
            blockers.append("TARGET_LOTS_MUST_EXCEED_CURRENT_LOTS")
        elif desired > base_lots + 1:
            blockers.append("ONE_STEP_SCALE_ONLY_REQUIRES_50_TRADES_PER_SIZE")
        if step_trades < min_scale_trades:
            blockers.append(f"STAGE_TRADES_UNDER_{min_scale_trades}")
        if step_exp <= 0.0:
            blockers.append("NON_POSITIVE_STAGE_EXPECTANCY")
        if eq_growth < equity_step:
            blockers.append(f"EQUITY_GROWTH_UNDER_{int(equity_step)}_INR")

        max_equity_supported_lots = base_lots + max(0, math.floor(float(eq_growth) / float(equity_step)))
        gate_progress = {
            "stage_trades_at_current_size": {"current": step_trades, "required": min_scale_trades},
            "stage_expectancy_inr": {"current": step_exp, "required_gt": 0.0},
            "stage_baseline_equity_inr": float(baseline_eq),
            "current_equity_inr": float(eff_equity),
            "equity_growth_inr": {"current": float(eq_growth), "required": float(equity_step)},
            "equity_supported_max_lots": max_equity_supported_lots,
        }

    eligible = len(blockers) == 0
    return {
        "strategy_code": code,
        "current_stage": current_stage,
        "current_stage_label": STAGE_LABELS.get(current_stage, current_stage),
        "allowed_max_lots": current_lots,
        "lifecycle_mode": ver.lifecycle_mode,
        "live_eligible": bool(ver.live_eligible),
        "next_stage": next_stage,
        "next_allowed_lots": next_allowed_lots,
        "eligible_for_next_stage": eligible,
        "blockers": blockers,
        "gate_progress": gate_progress,
        "paper_summary": paper_summary,
        "live_stage_summary": live_stage_summary,
        "demotion": demotion_info,
        "safety_lock": {
            "live_safety_review_required": safety_locked,
            "incident_reason": safety_reason,
            "incident_at": (
                profile.live_safety_incident_at.isoformat()
                if (profile is not None and profile.live_safety_incident_at)
                else None
            ),
            "reviewed_at": (
                profile.live_safety_reviewed_at.isoformat()
                if (profile is not None and profile.live_safety_reviewed_at)
                else None
            ),
        },
        "stage_entered_at": ver.stage_entered_at.isoformat() if ver.stage_entered_at else None,
        "stage_baseline_equity_inr": str(ver.stage_baseline_equity_inr.quantize(Decimal("0.01"))),
        "ladder_enforce_live_gate": bool(settings.ladder_enforce_live_gate),
    }


async def advance_strategy_scaling_stage(
    db: AsyncSession,
    *,
    strategy_code: str,
    user_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    current_equity_inr: Decimal | None = None,
    target_lots: int | None = None,
) -> dict[str, Any]:
    """Attempt to advance a strategy along the Phase 5 scaling ladder; fail closed on any unmet gate."""
    state = await evaluate_strategy_scaling_ladder(
        db,
        strategy_code=strategy_code,
        user_id=user_id,
        current_equity_inr=current_equity_inr,
        target_lots=target_lots,
        apply_auto_demotion=True,
    )
    code = state["strategy_code"]
    ver = await _get_active_strategy_version(db, strategy_code=code)
    if ver is None:
        raise NotFoundError("Strategy", code)

    if not state["eligible_for_next_stage"]:
        db.add(
            RiskEvent(
                user_id=user_id,
                event_type="SCALING_LADDER_BLOCKED",
                severity="WARNING",
                message=f"Blocked scale-up for {code}: {', '.join(state['blockers'])}",
                metadata_payload={"strategy_code": code, "blockers": state["blockers"]},
                occurred_at=utc_now(),
            )
        )
        await record_audit_log(
            db,
            action="SCALING_LADDER_BLOCKED",
            resource_type="strategy_version",
            actor_user_id=actor_user_id,
            resource_id=str(ver.id),
            details={"strategy_code": code, "blockers": state["blockers"], "target_lots": target_lots},
        )
        await db.commit()
        raise SafetyViolationError(
            f"Scaling ladder gate blocked scale-up for {code}: {', '.join(state['blockers'])}",
            code="SCALING_LADDER_GATE_BLOCKED",
            details=state,
        )

    profile = await get_or_create_risk_profile(db, user_id)
    now = utc_now()
    eff_equity = current_equity_inr if current_equity_inr is not None else profile.capital_inr
    new_stage = str(state["next_stage"])
    new_lots = int(state["next_allowed_lots"])

    ver.scaling_stage = new_stage
    ver.allowed_max_lots = new_lots
    ver.lifecycle_mode = "LIVE_ELIGIBLE"
    ver.live_eligible = True
    ver.promoted_at = ver.promoted_at or now
    ver.stage_entered_at = now
    ver.stage_baseline_equity_inr = eff_equity.quantize(Decimal("0.01"))
    ver.demoted_at = None
    ver.demotion_reason = None
    ver.shadow_metrics = {
        **(ver.shadow_metrics or {}),
        "ladder_last_transition_at": now.isoformat(),
        "ladder_stage": new_stage,
        "allowed_max_lots": new_lots,
    }

    await record_audit_log(
        db,
        action="STRATEGY_SCALING_ADVANCED",
        resource_type="strategy_version",
        actor_user_id=actor_user_id,
        resource_id=str(ver.id),
        details={
            "strategy_code": code,
            "new_stage": new_stage,
            "allowed_max_lots": new_lots,
            "baseline_equity_inr": str(ver.stage_baseline_equity_inr),
        },
    )
    await _notifier.emit(
        db,
        user_id=user_id,
        event_type=NotificationType.NEW_OPPORTUNITY,
        severity="INFO",
        title=f"Scaling Ladder Advanced: {code} -> {new_stage}",
        message=f"{code} promoted to {new_stage} (max {new_lots} lot(s), baseline ₹{ver.stage_baseline_equity_inr}).",
        dedup_key=f"ladder-{code}-{new_stage}-{new_lots}-{now.strftime('%Y%m%d%H%M')}",
    )
    await db.commit()
    return await evaluate_strategy_scaling_ladder(
        db,
        strategy_code=code,
        user_id=user_id,
        current_equity_inr=eff_equity,
        apply_auto_demotion=False,
    )


async def list_strategy_scaling_ladders(
    db: AsyncSession,
    *,
    user_id: uuid.UUID | None = None,
    current_equity_inr: Decimal | None = None,
) -> list[dict[str, Any]]:
    """Return Phase 5 scaling ladder state across all registered strategies."""
    await sync_strategy_catalog(db)
    out: list[dict[str, Any]] = []
    for code in sorted(STRATEGY_BY_CODE.keys()):
        out.append(
            await evaluate_strategy_scaling_ladder(
                db,
                strategy_code=code,
                user_id=user_id,
                current_equity_inr=current_equity_inr,
                apply_auto_demotion=True,
            )
        )
    return out


async def resolve_live_ladder_lot_cap(
    db: AsyncSession,
    *,
    strategy_code: str | None,
    user_id: uuid.UUID,
    requested_lots: int | None = None,
) -> int | None:
    """Enforce safety-review lock, 30-trade demotion, and Phase 5 live lot caps before live trades.

    Returns an integer max lot cap when ladder cap applies (or None when unenforced legacy bypass is active).
    """
    profile = await get_or_create_risk_profile(db, user_id)
    if profile.live_safety_review_required:
        raise SafetyViolationError(
            "Live trading is OFF until manual safety review is cleared "
            f"({profile.live_safety_incident_reason or 'SAFETY_INCIDENT'}).",
            code="SAFETY_INCIDENT_REVIEW_REQUIRED",
        )

    if not strategy_code:
        return None
    code = strategy_code.strip().upper()
    settings = get_settings()

    demotion = await evaluate_and_apply_auto_demotion(db, strategy_code=code, user_id=user_id, commit=True)
    if demotion["demoted_now"] or demotion["is_demoted"]:
        raise SafetyViolationError(
            f"Strategy {code} auto-demoted to SHADOW ({demotion['demotion_reason']}); re-qualify before live use.",
            code="STRATEGY_AUTO_DEMOTED",
            details=demotion,
        )

    ver = await _get_active_strategy_version(db, strategy_code=code)
    if ver is None:
        if settings.ladder_enforce_live_gate or settings.strategy_enforce_promotion_gate:
            raise SafetyViolationError(f"Unknown strategy {code} blocked from live execution.", code="LADDER_UNKNOWN")
        return None

    enforce = bool(settings.ladder_enforce_live_gate)
    stage = ver.scaling_stage or STAGE_PAPER_SHADOW
    max_lots = int(ver.allowed_max_lots or 0)

    if enforce and (stage == STAGE_PAPER_SHADOW or not ver.live_eligible or max_lots <= 0):
        raise SafetyViolationError(
            f"Strategy {code} is in {stage} stage and not cleared for live execution; "
            "complete >=6w & >=50 positive paper trades (DD < 8%) and advance on /strategy-lab.",
            code="SCALING_LADDER_LIVE_BLOCKED",
        )

    if max_lots > 0:
        if requested_lots is not None and requested_lots > max_lots:
            raise SafetyViolationError(
                f"Requested {requested_lots} lot(s) exceeds Phase 5 {stage} cap of {max_lots} lot(s) for {code}.",
                code="SCALING_LADDER_LOT_CAP_EXCEEDED",
            )
        return max_lots
    return None
