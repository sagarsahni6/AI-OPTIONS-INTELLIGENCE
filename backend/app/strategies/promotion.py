"""Strategy shadow-mode tracking & promotion gate enforcement (Phase 3 Research Honesty)."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, SafetyViolationError
from app.core.time_utils import to_utc, utc_now
from app.models.backtest import BacktestMetric, BacktestParameter, BacktestRun
from app.models.strategy import StrategyTemplate, StrategyVersion
from app.models.trading import TradeJournal
from app.risk.profit_gates import (
    backtest_baseline_qualification,
    expectancy_divergence_pct,
    normalize_backtest_expectancy,
)
from app.strategies.registry import STRATEGY_BY_CODE, sync_strategy_catalog


async def evaluate_strategy_shadow_promotion(
    db: AsyncSession,
    *,
    strategy_code: str,
    underlying_name: str | None = None,
    min_shadow_days: int | None = None,
    min_shadow_trades: int | None = None,
    max_divergence_pct: float | None = None,
) -> dict[str, Any]:
    """Evaluate a strategy's live-data PAPER shadow performance vs recorded backtest before live promotion.

    Promotion to LIVE_ELIGIBLE requires ALL of:
      1. shadow_days >= 28 (4 weeks of live-data shadow runtime)
      2. shadow_trades >= 30 closed shadow/paper trades
      3. shadow_net_expectancy_inr > 0 (positive net expectancy after full costs)
      4. Qualified recorded backtest baseline (H12: non-synthetic, OOS
         basis, >=30 OOS trades) with positive expectancy and < 30%
         divergence on a per-lot, per-unit-max-loss basis
    """
    settings = get_settings()
    code = strategy_code.strip().upper()
    days_floor = int(min_shadow_days if min_shadow_days is not None else settings.strategy_shadow_min_days)
    trades_floor = int(min_shadow_trades if min_shadow_trades is not None else settings.strategy_shadow_min_trades)
    max_div = float(
        max_divergence_pct if max_divergence_pct is not None else settings.strategy_shadow_max_divergence_pct
    )

    stmt = select(TradeJournal).where(
        TradeJournal.strategy_code == code,
        TradeJournal.execution_mode == "PAPER",
        TradeJournal.outcome_status.in_(["WIN", "LOSS", "BREAKEVEN"]),
    )
    if underlying_name:
        stmt = stmt.where(TradeJournal.underlying_name == underlying_name.strip().upper())
    journal_rows = (await db.scalars(stmt.order_by(TradeJournal.created_at.asc()))).all()

    shadow_trades = len(journal_rows)
    shadow_days = 0
    shadow_expectancy = 0.0
    shadow_net_pnl = 0.0
    shadow_avg_loss: float | None = None
    if journal_rows:
        pnls = [float(r.net_pnl_inr) for r in journal_rows]
        shadow_net_pnl = round(sum(pnls), 2)
        shadow_expectancy = round(shadow_net_pnl / float(shadow_trades), 2)
        losses = [abs(p) for p in pnls if p < 0]
        shadow_avg_loss = round(sum(losses) / len(losses), 2) if losses else None
        ts_points = [
            to_utc(t)
            for r in journal_rows
            for t in (r.entry_ts or r.created_at, r.exit_ts or r.created_at)
            if t is not None
        ]
        if len(ts_points) >= 2:
            shadow_days = max(0, (max(ts_points) - min(ts_points)).days)

    # Locate most recent non-synthetic recorded/CSV completed backtest for this strategy
    bt_stmt = select(BacktestRun).where(
        BacktestRun.status == "COMPLETED",
        BacktestRun.is_synthetic.is_(False),
    )
    if underlying_name:
        bt_stmt = bt_stmt.where(BacktestRun.underlying_name == underlying_name.strip().upper())
    bt_runs = (await db.scalars(bt_stmt.order_by(desc(BacktestRun.completed_at)).limit(40))).all()

    bt_expectancy: float | None = None
    bt_pf: float | None = None
    bt_data_source: str | None = None
    bt_run_id: str | None = None
    bt_oos_trades = 0
    bt_qualification = "NO_BACKTEST"
    bt_basis_per_lot: float | None = None
    for run in bt_runs:
        param = await db.scalar(select(BacktestParameter).where(BacktestParameter.backtest_run_id == run.id))
        if param and str((param.strategy_params or {}).get("strategy_code") or "").upper() == code:
            metric = await db.scalar(select(BacktestMetric).where(BacktestMetric.backtest_run_id == run.id))
            if metric is None:
                continue
            qualified, reason, oos_trades = backtest_baseline_qualification(
                is_synthetic=bool(run.is_synthetic),
                data_source=run.data_source,
                total_trades=int(metric.total_trades or 0),
                validation_config=param.validation_config or {},
            )
            bt_qualification = reason
            bt_oos_trades = oos_trades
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
            # Per-unit-max-loss basis: persisted avg max loss per lot when
            # present, else average loser per lot as the observable proxy.
            bt_ml = vc.get("avg_max_loss_per_lot_inr")
            if bt_ml:
                bt_basis_per_lot = float(bt_ml)
            elif metric.avg_loser_inr and float(metric.avg_loser_inr) > 0:
                lots_f = float(avg_lots) if avg_lots else 1.0
                bt_basis_per_lot = float(metric.avg_loser_inr) / max(lots_f, 1e-9)
            bt_pf = float(metric.profit_factor)
            bt_data_source = run.data_source
            bt_run_id = str(run.id)
            break

    divergence_pct: float | None = None
    if bt_expectancy is not None and bt_expectancy > 0.0 and shadow_trades > 0:
        divergence_pct = expectancy_divergence_pct(
            shadow_expectancy_inr=shadow_expectancy,
            shadow_avg_loss_inr=shadow_avg_loss,
            backtest_expectancy_inr=bt_expectancy,
            backtest_avg_loss_inr=bt_basis_per_lot,
        )

    blockers: list[str] = []
    if shadow_days < days_floor:
        blockers.append(f"SHADOW_WINDOW_UNDER_{days_floor}_DAYS")
    if shadow_trades < trades_floor:
        blockers.append(f"SHADOW_TRADES_UNDER_{trades_floor}")
    if shadow_expectancy <= 0.0:
        blockers.append("NON_POSITIVE_SHADOW_EXPECTANCY")
    if bt_expectancy is None:
        blockers.append("NO_RECORDED_BACKTEST_BASELINE")
    elif bt_expectancy <= 0.0:
        blockers.append("NON_POSITIVE_BACKTEST_EXPECTANCY")
    elif divergence_pct is None or divergence_pct >= max_div:
        blockers.append(f"SHADOW_BACKTEST_DIVERGENCE_GE_{int(max_div)}PCT")

    eligible = len(blockers) == 0
    return {
        "strategy_code": code,
        "eligible_for_live_promotion": eligible,
        "lifecycle_mode": "LIVE_ELIGIBLE" if eligible else "SHADOW",
        "shadow_days": shadow_days,
        "required_shadow_days": days_floor,
        "shadow_trades": shadow_trades,
        "required_shadow_trades": trades_floor,
        "shadow_net_pnl_inr": round(shadow_net_pnl, 2),
        "shadow_net_expectancy_inr": round(shadow_expectancy, 2),
        "backtest_expectancy_inr": round(bt_expectancy, 2) if bt_expectancy is not None else None,
        "backtest_profit_factor": round(bt_pf, 2) if bt_pf is not None else None,
        "backtest_data_source": bt_data_source,
        "backtest_run_id": bt_run_id,
        "backtest_oos_trades": bt_oos_trades,
        "backtest_qualification": bt_qualification,
        "shadow_avg_loss_inr": shadow_avg_loss,
        "backtest_basis_per_lot_inr": round(bt_basis_per_lot, 2) if bt_basis_per_lot is not None else None,
        "divergence_basis": "PER_LOT_PER_UNIT_MAX_LOSS",
        "divergence_pct": divergence_pct,
        "max_divergence_pct": max_div,
        "blockers": blockers,
    }


async def promote_strategy_to_live(
    db: AsyncSession,
    *,
    strategy_code: str,
    underlying_name: str | None = None,
    actor_user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Promote strategy version from SHADOW to LIVE_ELIGIBLE only if all Phase 3 gates pass."""
    versions = await sync_strategy_catalog(db)
    code = strategy_code.strip().upper()
    ver = versions.get(code)
    if ver is None:
        raise NotFoundError("Strategy", code)

    eval_res = await evaluate_strategy_shadow_promotion(
        db,
        strategy_code=code,
        underlying_name=underlying_name,
    )
    ver.shadow_metrics = eval_res
    if not eval_res["eligible_for_live_promotion"]:
        ver.lifecycle_mode = "SHADOW"
        ver.live_eligible = False
        await db.commit()
        raise SafetyViolationError(
            "Strategy promotion gate rejected live activation: " + ", ".join(eval_res["blockers"]),
            code="STRATEGY_PROMOTION_GATE_BLOCKED",
            details=eval_res,
        )

    ver.lifecycle_mode = "LIVE_ELIGIBLE"
    ver.live_eligible = True
    ver.promoted_at = utc_now()
    await record_audit_log(
        db,
        action="STRATEGY_PROMOTED_TO_LIVE",
        resource_type="strategy_version",
        actor_user_id=actor_user_id,
        resource_id=str(ver.id),
        details=eval_res,
    )
    await db.commit()
    return {
        **eval_res,
        "live_eligible": True,
        "promoted_at": ver.promoted_at.isoformat() if ver.promoted_at else None,
    }


async def list_strategy_shadow_statuses(
    db: AsyncSession,
    *,
    underlying_name: str | None = None,
) -> list[dict[str, Any]]:
    """Return Phase 3 shadow evaluation status across every registered strategy."""
    versions = await sync_strategy_catalog(db)
    out: list[dict[str, Any]] = []
    for spec_code in sorted(STRATEGY_BY_CODE.keys()):
        ver = versions.get(spec_code)
        res = await evaluate_strategy_shadow_promotion(
            db,
            strategy_code=spec_code,
            underlying_name=underlying_name,
        )
        out.append(
            {
                **res,
                "stored_lifecycle_mode": ver.lifecycle_mode if ver else "SHADOW",
                "stored_live_eligible": bool(ver.live_eligible) if ver else False,
                "promoted_at": ver.promoted_at.isoformat() if (ver and ver.promoted_at) else None,
            }
        )
    return out


async def assert_strategy_live_eligible(db: AsyncSession, *, strategy_code: str) -> None:
    """Block unpromoted SHADOW strategies when strategy_enforce_promotion_gate is enabled."""
    if not get_settings().strategy_enforce_promotion_gate:
        return
    code = strategy_code.strip().upper()
    tpl = await db.scalar(select(StrategyTemplate).where(StrategyTemplate.strategy_code == code))
    if tpl is None:
        raise SafetyViolationError(
            f"Unknown strategy {code} blocked from live execution.",
            code="STRATEGY_NOT_PROMOTED",
        )
    ver = await db.scalar(
        select(StrategyVersion).where(StrategyVersion.template_id == tpl.id, StrategyVersion.is_active.is_(True))
    )
    if ver is None or not ver.live_eligible or ver.lifecycle_mode != "LIVE_ELIGIBLE":
        raise SafetyViolationError(
            f"Strategy {code} is in {ver.lifecycle_mode if ver else 'SHADOW'} mode and not live-eligible; "
            "complete >=4 weeks & >=30 shadow trades before promoting to live.",
            code="STRATEGY_PROMOTION_REQUIRED",
        )
