from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.core.config import UserRole
from app.core.exceptions import NotFoundError
from app.database.session import get_db_session
from app.models.backtest import BacktestMetric, BacktestReport, BacktestRun, BacktestTrade
from app.models.user import User

router = APIRouter(prefix="/backtests", tags=["Backtesting"])


class RunBacktestRequest(BaseModel):
    strategy_code: str = Field(default="LONG_CALL_MOMENTUM")
    underlying_name: str = Field(default="NIFTY")
    start_date: date = Field(default=date(2026, 11, 2))
    end_date: date = Field(default=date(2026, 11, 13))
    initial_capital_inr: Decimal = Field(default=Decimal("50000.00"), gt=Decimal("0"))
    stop_loss_pct: Decimal = Field(default=Decimal("0.25"), gt=Decimal("0"), lt=Decimal("1"))
    target_pct: Decimal = Field(default=Decimal("0.50"), gt=Decimal("0"), lt=Decimal("5"))
    slippage_bps: Decimal = Field(default=Decimal("15.0"), ge=Decimal("0"))


@router.post("")
async def create_backtest(
    payload: RunBacktestRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    backtester = EventDrivenBacktester()
    cfg = BacktestConfig(
        strategy_code=payload.strategy_code,
        underlying_name=payload.underlying_name.upper(),
        start_date=payload.start_date,
        end_date=payload.end_date,
        initial_capital_inr=payload.initial_capital_inr,
        stop_loss_pct=payload.stop_loss_pct,
        target_pct=payload.target_pct,
        slippage_bps=payload.slippage_bps,
    )
    return await backtester.run_and_persist(db, user_id=current_user.id, cfg=cfg)


@router.get("")
async def list_backtests(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=20, ge=1, le=100),
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(BacktestRun)
            .where(BacktestRun.user_id == current_user.id)
            .order_by(desc(BacktestRun.started_at))
            .limit(limit)
        )
    ).all()
    out: list[dict[str, Any]] = []
    for r in rows:
        metric = await db.scalar(select(BacktestMetric).where(BacktestMetric.backtest_run_id == r.id))
        out.append(
            {
                "id": str(r.id),
                "underlying_name": r.underlying_name,
                "data_source": r.data_source,
                "dataset_version": r.dataset_version,
                "start_date": r.start_date.isoformat(),
                "end_date": r.end_date.isoformat(),
                "status": r.status,
                "net_pnl_inr": str(metric.net_pnl_inr) if metric else "0.00",
                "total_trades": metric.total_trades if metric else 0,
                "win_rate_pct": str(metric.win_rate_pct) if metric else "0.00",
            }
        )
    return out


@router.get("/{backtest_id}")
async def get_backtest_detail(
    backtest_id: uuid.UUID,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    run = await db.scalar(select(BacktestRun).where(BacktestRun.id == backtest_id))
    if run is None:
        raise NotFoundError("Backtest", str(backtest_id))
    metric = await db.scalar(select(BacktestMetric).where(BacktestMetric.backtest_run_id == run.id))
    report = await db.scalar(select(BacktestReport).where(BacktestReport.backtest_run_id == run.id))
    return {
        "id": str(run.id),
        "underlying_name": run.underlying_name,
        "data_source": run.data_source,
        "dataset_version": run.dataset_version,
        "software_version": run.software_version,
        "start_date": run.start_date.isoformat(),
        "end_date": run.end_date.isoformat(),
        "status": run.status,
        "metrics": {
            "total_trades": metric.total_trades,
            "net_pnl_inr": str(metric.net_pnl_inr),
            "win_rate_pct": str(metric.win_rate_pct),
            "profit_factor": str(metric.profit_factor),
            "expectancy_inr": str(metric.expectancy_inr),
            "max_drawdown_pct": str(metric.max_drawdown_pct),
            "sharpe_ratio": str(metric.sharpe_ratio),
            "sortino_ratio": str(metric.sortino_ratio),
            "regime_breakdown": metric.regime_breakdown,
        }
        if metric
        else None,
        "reports": {
            "walk_forward": report.walk_forward_summary,
            "monte_carlo": report.monte_carlo_summary,
            "sensitivity": report.sensitivity_summary,
            "benchmark_comparison": report.benchmark_comparison,
            "equity_curve": report.equity_curve,
        }
        if report
        else None,
    }


@router.get("/{backtest_id}/trades")
async def get_backtest_trades(
    backtest_id: uuid.UUID,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(BacktestTrade).where(BacktestTrade.backtest_run_id == backtest_id).order_by(BacktestTrade.entry_ts)
        )
    ).all()
    return [
        {
            "id": str(t.id),
            "trading_symbol": t.trading_symbol,
            "quantity": t.quantity,
            "entry_ts": t.entry_ts.isoformat(),
            "exit_ts": t.exit_ts.isoformat(),
            "entry_price": str(t.entry_price),
            "exit_price": str(t.exit_price),
            "gross_pnl_inr": str(t.gross_pnl_inr),
            "charges_inr": str(t.charges_inr),
            "slippage_inr": str(t.slippage_inr),
            "net_pnl_inr": str(t.net_pnl_inr),
            "market_regime": t.market_regime,
            "exit_reason": t.exit_reason,
        }
        for t in rows
    ]


@router.get("/{backtest_id}/metrics")
async def get_backtest_metrics(
    backtest_id: uuid.UUID,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    detail = await get_backtest_detail(backtest_id, _user, db)
    return detail["metrics"] or {}
