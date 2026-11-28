from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.core.exceptions import NotFoundError
from app.database.session import get_db_session
from app.models.system import NotificationEvent
from app.models.user import User

router = APIRouter(prefix="/notifications", tags=["Notifications"])


@router.get("")
async def list_notifications(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=30, ge=1, le=100),
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(NotificationEvent)
            .where(NotificationEvent.user_id == current_user.id)
            .order_by(desc(NotificationEvent.sent_at))
            .limit(limit)
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "event_type": r.event_type,
            "severity": r.severity,
            "title": r.title,
            "message": r.message,
            "is_read": r.is_read,
            "sent_at": r.sent_at.isoformat(),
        }
        for r in rows
    ]


@router.post("/{notification_id}/read")
async def mark_notification_read(
    notification_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = await db.scalar(
        select(NotificationEvent).where(
            NotificationEvent.id == notification_id,
            NotificationEvent.user_id == current_user.id,
        )
    )
    if row is None:
        raise NotFoundError("Notification", str(notification_id))
    row.is_read = True
    await db.commit()
    return {"id": str(row.id), "is_read": True}
