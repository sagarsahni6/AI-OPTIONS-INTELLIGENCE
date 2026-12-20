from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.database.session import get_db_session
from app.journal.coach import (
    build_weekly_coach_report,
    generate_trade_review,
    get_journal_detail,
    get_review_for_journal,
)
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


# Coach routes are registered before /{journal_id} so "coach" is never
# captured as a journal id.


@router.get("/coach/weekly")
async def weekly_coach_report(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    days: int = Query(default=28, ge=1, le=365),
) -> dict[str, Any]:
    """Trailing-window coach aggregates (costliest habits, setups, trend)."""
    return await build_weekly_coach_report(db, user_id=current_user.id, days=days)


@router.get("/{journal_id}")
async def journal_entry_detail(
    journal_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Journal entry plus assembled plan-vs-actual facts (no generation)."""
    return await get_journal_detail(db, user_id=current_user.id, journal_id=journal_id)


@router.get("/{journal_id}/review")
async def get_trade_review(
    journal_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Cached coach review for this entry, or {"review": null}."""
    review = await get_review_for_journal(db, user_id=current_user.id, journal_id=journal_id)
    return {"review": review}


@router.post("/{journal_id}/review")
async def create_trade_review(
    journal_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    regenerate: bool = Query(default=False),
) -> dict[str, Any]:
    """Generate the coach review (deterministic rules + grounded narrative)."""
    return await generate_trade_review(db, user_id=current_user.id, journal_id=journal_id, regenerate=regenerate)
