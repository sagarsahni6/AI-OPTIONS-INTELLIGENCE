from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.database.session import get_db_session
from app.models.trading import TradeJournal
from app.models.user import User

router = APIRouter(prefix="/journal", tags=["Journal"])


@router.get("")
async def list_journal_entries(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    execution_mode: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    stmt = select(TradeJournal).where(TradeJournal.user_id == current_user.id)
    if execution_mode:
        stmt = stmt.where(TradeJournal.execution_mode == execution_mode.upper())
    rows = (await db.scalars(stmt.order_by(desc(TradeJournal.created_at)).limit(limit))).all()
    return [
        {
            "id": str(r.id),
            "execution_mode": r.execution_mode,
            "underlying_name": r.underlying_name,
            "trading_symbol": r.trading_symbol,
            "strategy_code": r.strategy_code,
            "market_regime": r.market_regime,
            "outcome_status": r.outcome_status,
            "net_pnl_inr": str(r.net_pnl_inr),
            "charges_inr": str(r.charges_inr),
            "slippage_inr": str(r.slippage_inr),
            "entry_ts": r.entry_ts.isoformat() if r.entry_ts else None,
            "exit_ts": r.exit_ts.isoformat() if r.exit_ts else None,
            "notes": r.notes,
        }
        for r in rows
    ]
