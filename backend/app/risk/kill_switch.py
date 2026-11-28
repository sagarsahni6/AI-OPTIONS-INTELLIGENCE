from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter
from app.core.time_utils import utc_now
from app.models.paper import PaperAccount, PaperOrder
from app.models.risk import KillSwitchEvent, RiskEvent, RiskProfile
from app.models.trading import BrokerOrder


async def get_or_create_risk_profile(db: AsyncSession, user_id: uuid.UUID) -> RiskProfile:
    profile = await db.scalar(select(RiskProfile).where(RiskProfile.user_id == user_id))
    if profile is None:
        profile = RiskProfile(user_id=user_id)
        db.add(profile)
        await db.flush()
    return profile


async def activate_kill_switch(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    trigger_source: str,
    reason: str,
    broker: BrokerAdapter | None = None,
) -> dict[str, Any]:
    """Activate global kill switch and cancel pending orders only after broker/engine confirmation."""
    profile = await get_or_create_risk_profile(db, user_id)
    profile.kill_switch_active = True

    cancelled_count = 0
    uncertain_count = 0

    # 1. Cancel open paper orders
    paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
    if paper_acc is not None:
        open_paper = (
            await db.scalars(
                select(PaperOrder).where(
                    PaperOrder.paper_account_id == paper_acc.id,
                    PaperOrder.status.in_(["OPEN", "PARTIAL"]),
                )
            )
        ).all()
        for po in open_paper:
            po.status = "CANCELLED"
            po.rejection_reason = f"KILL_SWITCH:{reason}"
            cancelled_count += 1

    # 2. Cancel pending live broker orders — never assume cancelled until broker confirms
    pending_live = (
        await db.scalars(
            select(BrokerOrder).where(
                BrokerOrder.user_id == user_id,
                BrokerOrder.status.in_(["PENDING_SUBMIT", "SUBMITTED", "OPEN", "PARTIAL"]),
            )
        )
    ).all()
    for bo in pending_live:
        if broker is not None and bo.broker_order_id:
            res = await broker.cancel_order(bo.broker_order_id)
            if res.accepted:
                bo.status = "CANCEL_REQUESTED"
                cancelled_count += 1
            else:
                uncertain_count += 1
        else:
            uncertain_count += 1

    db.add(
        KillSwitchEvent(
            user_id=user_id,
            action="ACTIVATED",
            trigger_source=trigger_source,
            reason=reason,
            cancelled_orders_count=cancelled_count,
            occurred_at=utc_now(),
        )
    )
    db.add(
        RiskEvent(
            user_id=user_id,
            event_type="KILL_SWITCH_ACTIVATED",
            severity="CRITICAL",
            message=reason,
            metadata_payload={
                "trigger_source": trigger_source,
                "cancelled_orders_count": cancelled_count,
                "uncertain_cancellations": uncertain_count,
            },
            occurred_at=utc_now(),
        )
    )
    await record_audit_log(
        db,
        action="KILL_SWITCH_ACTIVATED",
        resource_type="risk_profile",
        actor_user_id=user_id,
        resource_id=str(profile.id),
        details={
            "trigger_source": trigger_source,
            "reason": reason,
            "cancelled_orders_count": cancelled_count,
        },
    )
    await db.commit()
    return {
        "kill_switch_active": True,
        "cancelled_orders_count": cancelled_count,
        "uncertain_cancellations": uncertain_count,
        "reason": reason,
    }


async def deactivate_kill_switch(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    reason: str,
) -> dict[str, Any]:
    profile = await get_or_create_risk_profile(db, user_id)
    profile.kill_switch_active = False
    db.add(
        KillSwitchEvent(
            user_id=user_id,
            action="DEACTIVATED",
            trigger_source="MANUAL",
            reason=reason,
            cancelled_orders_count=0,
            occurred_at=utc_now(),
        )
    )
    await record_audit_log(
        db,
        action="KILL_SWITCH_DEACTIVATED",
        resource_type="risk_profile",
        actor_user_id=user_id,
        resource_id=str(profile.id),
        details={"reason": reason},
    )
    await db.commit()
    return {"kill_switch_active": False, "reason": reason}
