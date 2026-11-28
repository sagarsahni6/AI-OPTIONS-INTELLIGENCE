from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_roles
from app.core.config import UserRole
from app.core.exceptions import NotFoundError
from app.database.session import get_db_session
from app.models.trading import TradeSignal
from app.models.user import User

router = APIRouter(prefix="/signals", tags=["Signals"])


@router.get("")
async def list_signals(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=25, ge=1, le=100),
) -> list[dict[str, Any]]:
    rows = (await db.scalars(select(TradeSignal).order_by(desc(TradeSignal.created_at)).limit(limit))).all()
    return [
        {
            "id": str(r.id),
            "strategy_version_id": str(r.strategy_version_id),
            "underlying_name": r.underlying_name,
            "direction": r.direction,
            "status": r.status,
            "quality_score": str(r.quality_score),
            "data_timestamp": r.data_timestamp.isoformat(),
            "signal_payload": r.signal_payload,
        }
        for r in rows
    ]


@router.get("/{signal_id}")
async def get_signal(
    signal_id: uuid.UUID,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = await db.scalar(select(TradeSignal).where(TradeSignal.id == signal_id))
    if row is None:
        raise NotFoundError("Signal", str(signal_id))
    return {
        "id": str(row.id),
        "strategy_version_id": str(row.strategy_version_id),
        "underlying_name": row.underlying_name,
        "direction": row.direction,
        "status": row.status,
        "quality_score": str(row.quality_score),
        "data_timestamp": row.data_timestamp.isoformat(),
        "signal_payload": row.signal_payload,
    }


@router.post("/{signal_id}/validate")
async def validate_signal(
    signal_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = await db.scalar(select(TradeSignal).where(TradeSignal.id == signal_id))
    if row is None:
        raise NotFoundError("Signal", str(signal_id))
    row.status = "VALIDATED"
    await record_audit_log(
        db,
        action="SIGNAL_VALIDATED",
        resource_type="trade_signal",
        actor_user_id=current_user.id,
        resource_id=str(row.id),
    )
    await db.commit()
    return {"id": str(row.id), "status": row.status}


@router.post("/{signal_id}/dismiss")
async def dismiss_signal(
    signal_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = await db.scalar(select(TradeSignal).where(TradeSignal.id == signal_id))
    if row is None:
        raise NotFoundError("Signal", str(signal_id))
    row.status = "DISMISSED"
    await record_audit_log(
        db,
        action="SIGNAL_DISMISSED",
        resource_type="trade_signal",
        actor_user_id=current_user.id,
        resource_id=str(row.id),
    )
    await db.commit()
    return {"id": str(row.id), "status": row.status}
