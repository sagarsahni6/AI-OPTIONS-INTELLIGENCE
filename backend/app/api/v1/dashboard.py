from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.brokers.factory import get_broker_adapter
from app.core.config import DataProvenance, TradingMode, get_settings
from app.core.time_utils import format_ist_iso, is_nse_market_open, utc_now
from app.database.session import get_db_session
from app.market_data.ingestion.service import MarketDataService
from app.models.paper import PaperAccount, PaperPosition
from app.models.risk import DailyRiskSnapshot, RiskProfile
from app.models.trading import Position, TradeJournal, TradeProposal
from app.models.user import User

router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


@router.get("/overview")
async def get_dashboard_overview(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    settings = get_settings()
    is_paper = settings.trading_mode != TradingMode.LIVE_APPROVAL_REQUIRED
    provenance = DataProvenance.PAPER.value if is_paper else DataProvenance.LIVE.value

    risk_profile = await db.scalar(select(RiskProfile).where(RiskProfile.user_id == current_user.id))
    paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == current_user.id))

    if is_paper:
        total_capital = paper_acc.initial_capital_inr if paper_acc else settings.initial_capital_inr
        avail_funds = (
            (paper_acc.cash_balance_inr - paper_acc.reserved_margin_inr) if paper_acc else settings.initial_capital_inr
        )
        realized_pnl = paper_acc.realized_pnl_inr if paper_acc else Decimal("0.00")
        if paper_acc is not None:
            open_positions_count = (
                await db.scalar(
                    select(func.count())
                    .select_from(PaperPosition)
                    .where(
                        PaperPosition.paper_account_id == paper_acc.id,
                        PaperPosition.status == "OPEN",
                    )
                )
            ) or 0
            unrealized_pnl = (
                await db.scalar(
                    select(func.coalesce(func.sum(PaperPosition.unrealized_pnl_inr), Decimal("0.00"))).where(
                        PaperPosition.paper_account_id == paper_acc.id,
                        PaperPosition.status == "OPEN",
                    )
                )
            ) or Decimal("0.00")
        else:
            open_positions_count = 0
            unrealized_pnl = Decimal("0.00")
    else:
        total_capital = risk_profile.capital_inr if risk_profile else settings.initial_capital_inr
        avail_funds = total_capital
        open_positions_count = (
            await db.scalar(
                select(func.count())
                .select_from(Position)
                .where(Position.user_id == current_user.id, Position.status == "OPEN")
            )
        ) or 0
        realized_pnl = Decimal("0.00")
        unrealized_pnl = Decimal("0.00")

    pending_approvals = (
        await db.scalar(
            select(func.count())
            .select_from(TradeProposal)
            .where(TradeProposal.user_id == current_user.id, TradeProposal.status == "PROPOSED")
        )
    ) or 0

    daily_limit_pct = risk_profile.daily_loss_limit_pct if risk_profile else settings.daily_loss_limit_pct
    daily_limit_inr = (total_capital * daily_limit_pct / Decimal("100")).quantize(Decimal("0.01"))
    daily_loss_remaining = max(Decimal("0.00"), daily_limit_inr + min(Decimal("0.00"), realized_pnl + unrealized_pnl))

    return {
        "provenance": provenance,
        "trading_mode": settings.trading_mode.value,
        "live_execution_enabled": settings.live_execution_enabled,
        "total_capital_inr": str(total_capital.quantize(Decimal("0.01"))),
        "available_funds_inr": str(avail_funds.quantize(Decimal("0.01"))),
        "today_realized_pnl_inr": str(realized_pnl.quantize(Decimal("0.01"))),
        "unrealized_pnl_inr": str(unrealized_pnl.quantize(Decimal("0.01"))),
        "weekly_pnl_inr": str(realized_pnl.quantize(Decimal("0.01"))),
        "max_drawdown_pct": "0.00",
        "daily_loss_remaining_inr": str(daily_loss_remaining.quantize(Decimal("0.01"))),
        "open_positions_count": int(open_positions_count),
        "pending_approvals_count": int(pending_approvals),
        "kill_switch_active": bool(risk_profile.kill_switch_active) if risk_profile else False,
        "market_regime": "WAIT",
        "broker_status": "CONNECTED_MOCK" if settings.broker_adapter == "mock" else "CONFIGURED",
        "ai_service_status": "CONFIGURED" if settings.nvidia_api_key else "UNCONFIGURED",
        "timestamp_utc": utc_now().isoformat(),
        "timestamp_ist": format_ist_iso(utc_now()),
    }


@router.get("/market-status")
async def get_market_status(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    now = utc_now()
    svc = MarketDataService(get_broker_adapter())
    indices = await svc.get_indices_quotes(db)
    return {
        "nse_market_open": is_nse_market_open(now),
        "timestamp_utc": now.isoformat(),
        "timestamp_ist": format_ist_iso(now),
        "indices": indices,
    }


@router.get("/performance")
async def get_dashboard_performance(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    rows = (await db.scalars(select(TradeJournal).where(TradeJournal.user_id == current_user.id))).all()
    total_trades = len([r for r in rows if r.outcome_status in {"WIN", "LOSS", "BREAKEVEN"}])
    wins = len([r for r in rows if r.outcome_status == "WIN"])
    net_pnl = sum((r.net_pnl_inr for r in rows), Decimal("0.00"))
    return {
        "total_closed_trades": total_trades,
        "win_count": wins,
        "win_rate_pct": str(round((wins / total_trades) * 100, 2)) if total_trades > 0 else "0.00",
        "net_pnl_inr": str(net_pnl),
        "provenance": DataProvenance.PAPER.value,
    }


@router.get("/system-health")
async def get_dashboard_system_health(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    settings = get_settings()
    snap = await db.scalar(
        select(DailyRiskSnapshot)
        .where(DailyRiskSnapshot.user_id == current_user.id)
        .order_by(DailyRiskSnapshot.trading_date.desc())
    )
    return {
        "broker_adapter": settings.broker_adapter,
        "nvidia_configured": bool(settings.nvidia_api_key),
        "live_execution_enabled": settings.live_execution_enabled,
        "daily_lockout": bool(snap.daily_lockout_triggered) if snap else False,
        "timestamp_utc": utc_now().isoformat(),
    }
