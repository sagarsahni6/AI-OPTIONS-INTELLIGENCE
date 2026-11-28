from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import correlation_id_ctx, redact_sensitive_data
from app.core.time_utils import utc_now
from app.models.system import AuditLog


async def record_audit_log(
    db: AsyncSession,
    *,
    action: str,
    resource_type: str,
    actor_user_id: uuid.UUID | None = None,
    resource_id: str | None = None,
    ip_address: str | None = None,
    details: dict[str, Any] | None = None,
) -> AuditLog:
    """Persist a sanitized audit trail record."""
    entry = AuditLog(
        actor_user_id=actor_user_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        correlation_id=correlation_id_ctx.get(),
        ip_address=ip_address,
        details=redact_sensitive_data(details or {}),
        occurred_at=utc_now(),
    )
    db.add(entry)
    await db.flush()
    return entry
