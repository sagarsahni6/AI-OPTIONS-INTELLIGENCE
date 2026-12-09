from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.brokers.factory import get_broker_adapter
from app.core.cache import shared_cache
from app.core.config import DataProvenance, TradingMode, get_settings
from app.core.market_session import get_nse_market_status
from app.core.time_utils import format_ist_iso, is_nse_market_open, to_utc, utc_now
from app.database.session import get_db_session
from app.market_data.ingestion.service import MarketDataService
from app.models.analytics import RegimeSnapshot
from app.models.market import MarketQuote
from app.models.paper import PaperAccount
from app.models.risk import DailyRiskSnapshot, RiskProfile
from app.models.trading import Position, TradeJournal, TradeProposal
from app.models.user import User
from app.paper_trading.engine import PaperTradingEngine
from app.risk.kill_switch import count_open_baskets

router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


def _compute_max_drawdown_pct(initial_capital: Decimal, pnls: list[Decimal]) -> Decimal:
    if initial_capital <= Decimal("0") or not pnls:
        return Decimal("0.00")
    equity = initial_capital
    peak = initial_capital
    max_dd = Decimal("0.00")
    for p in pnls:
        equity += p
        if equity > peak:
            peak = equity
        if peak > Decimal("0"):
            dd = ((peak - equity) / peak * Decimal("100")).quantize(Decimal("0.01"))
            if dd > max_dd:
                max_dd = dd
    return max_dd


@router.get("/overview")
async def get_dashboard_overview(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    settings = get_settings()
    is_paper = settings.trading_mode != TradingMode.LIVE_APPROVAL_REQUIRED
    provenance = DataProvenance.PAPER.value if is_paper else DataProvenance.LIVE.value
    mode_filter = "PAPER" if is_paper else "LIVE"

    risk_profile = await db.scalar(select(RiskProfile).where(RiskProfile.user_id == current_user.id))
    paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == current_user.id))

    if is_paper:
        fallback_cap = (
            risk_profile.capital_inr
            if (risk_profile and risk_profile.capital_inr > Decimal("0"))
            else settings.initial_capital_inr
        )
        total_capital = paper_acc.initial_capital_inr if paper_acc else fallback_cap
        avail_funds = (
            (paper_acc.cash_balance_inr - paper_acc.reserved_margin_inr) if paper_acc else fallback_cap
        )
        realized_pnl = paper_acc.realized_pnl_inr if paper_acc else Decimal("0.00")
        if paper_acc is not None:
            open_positions_count = await count_open_baskets(
                db, user_id=current_user.id, execution_mode="PAPER", paper_account_id=paper_acc.id
            )
            live_overlay = await PaperTradingEngine(get_broker_adapter()).get_open_positions_live_overlay(
                db, current_user.id, acc=paper_acc
            )
            unrealized_pnl = sum((mtm for _, mtm in live_overlay.values()), Decimal("0.00")).quantize(Decimal("0.01"))
        else:
            open_positions_count = 0
            unrealized_pnl = Decimal("0.00")
    else:
        total_capital = risk_profile.capital_inr if risk_profile else settings.initial_capital_inr
        avail_funds = total_capital
        try:
            funds = await get_broker_adapter().get_funds()
            avail_funds = funds.net_available_inr
        except Exception:
            pass
        open_positions = (
            await db.scalars(
                select(Position).where(
                    Position.user_id == current_user.id,
                    Position.status.in_(["OPEN", "EXIT_PENDING"]),
                )
            )
        ).all()
        open_positions_count = await count_open_baskets(db, user_id=current_user.id, execution_mode="LIVE")
        realized_pnl = sum((p.realized_pnl_inr for p in open_positions), Decimal("0.00"))
        unrealized_pnl = sum((p.unrealized_pnl_inr for p in open_positions), Decimal("0.00"))

    now = utc_now()
    week_cutoff = now - timedelta(days=7)
    closed_journal = (
        await db.scalars(
            select(TradeJournal)
            .where(
                TradeJournal.user_id == current_user.id,
                TradeJournal.execution_mode == mode_filter,
                TradeJournal.outcome_status.in_(["WIN", "LOSS", "BREAKEVEN"]),
            )
            .order_by(TradeJournal.exit_ts.asc())
        )
    ).all()
    weekly_pnl = sum(
        (
            r.net_pnl_inr
            for r in closed_journal
            if r.exit_ts is not None and r.exit_ts.replace(tzinfo=now.tzinfo) >= week_cutoff
        ),
        Decimal("0.00"),
    )
    if is_paper and not closed_journal:
        weekly_pnl = realized_pnl
    max_dd_pct = _compute_max_drawdown_pct(total_capital, [r.net_pnl_inr for r in closed_journal])

    pending_approvals = (
        await db.scalar(
            select(func.count())
            .select_from(TradeProposal)
            .where(TradeProposal.user_id == current_user.id, TradeProposal.status == "PROPOSED")
        )
    ) or 0

    latest_regime = await db.scalar(select(RegimeSnapshot).order_by(desc(RegimeSnapshot.snapshot_ts)).limit(1))
    latest_quote = await db.scalar(select(MarketQuote).order_by(desc(MarketQuote.quote_ts)).limit(1))
    latest_ts_utc = to_utc(latest_quote.quote_ts) if latest_quote is not None else None
    cached_latest = await shared_cache.get_json("market:latest_quote_ts")
    if isinstance(cached_latest, dict) and cached_latest.get("ts_utc"):
        try:
            cached_dt = to_utc(datetime.fromisoformat(str(cached_latest["ts_utc"])))
            if latest_ts_utc is None or cached_dt > latest_ts_utc:
                latest_ts_utc = cached_dt
        except Exception:
            pass
    freshness_status = "UNAVAILABLE"
    if latest_ts_utc is not None:
        age_ms = max(0, int((now - latest_ts_utc).total_seconds() * 1000))
        freshness_status = "FRESH" if age_ms <= settings.market_data_stale_ms else "STALE"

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
        "weekly_pnl_inr": str(weekly_pnl.quantize(Decimal("0.01"))),
        "max_drawdown_pct": str(max_dd_pct),
        "daily_loss_remaining_inr": str(daily_loss_remaining.quantize(Decimal("0.01"))),
        "risk_per_trade_pct": str(
            risk_profile.risk_per_trade_pct if risk_profile else settings.default_risk_per_trade_pct
        ),
        "daily_loss_limit_pct": str(daily_limit_pct),
        "open_positions_count": int(open_positions_count),
        "pending_approvals_count": int(pending_approvals),
        "kill_switch_active": bool(risk_profile.kill_switch_active) if risk_profile else False,
        "market_regime": latest_regime.regime if latest_regime else "WAIT",
        "broker_status": "CONNECTED_MOCK" if settings.broker_adapter == "mock" else "CONFIGURED",
        "ai_service_status": "CONFIGURED" if settings.nvidia_api_key else "UNCONFIGURED",
        "data_freshness": freshness_status,
        "latest_quote_ts_ist": format_ist_iso(latest_ts_utc) if latest_ts_utc else None,
        "timestamp_utc": now.isoformat(),
        "timestamp_ist": format_ist_iso(now),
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
        "market_session": get_nse_market_status(now).to_dict(),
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
