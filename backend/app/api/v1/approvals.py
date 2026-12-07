from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.core.exceptions import NotFoundError
from app.database.session import get_db_session
from app.execution.approval_service import ProposalApprovalService
from app.models.trading import TradeApproval, TradeProposal
from app.models.user import User

router = APIRouter(prefix="/approvals", tags=["Approvals"])


class CreateProposalRequest(BaseModel):
    trading_symbol: str = Field(min_length=2, max_length=128)
    strategy_code: str = Field(default="LONG_CALL_MOMENTUM")
    side: str = Field(default="BUY", pattern=r"^(BUY|SELL)$")
    order_type: str = Field(default="LIMIT", pattern=r"^(MARKET|LIMIT)$")
    stop_loss_price: Decimal | None = None
    target_price: Decimal | None = None
    ttl_seconds: int = Field(default=90, ge=15, le=300)
    legs: list[dict[str, Any]] | None = None
    max_loss_per_lot_inr: Decimal | None = None
    trailing_sl_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("50"))


class DecisionRequest(BaseModel):
    reason: str | None = None


def _svc() -> ProposalApprovalService:
    return ProposalApprovalService(get_broker_adapter())


def _serialize_proposal(p: TradeProposal) -> dict[str, Any]:
    return {
        "id": str(p.id),
        "execution_mode": p.execution_mode,
        "underlying_name": p.underlying_name,
        "trading_symbol": p.trading_symbol,
        "expiry_date": p.expiry_date.isoformat(),
        "strike_price": str(p.strike_price),
        "option_type": p.option_type,
        "side": p.side,
        "quantity": p.quantity,
        "order_type": p.order_type,
        "proposed_entry_price": str(p.proposed_entry_price),
        "stop_loss_price": str(p.stop_loss_price),
        "target_price": str(p.target_price),
        "max_loss_inr": str(p.max_loss_inr),
        "estimated_margin_inr": str(p.estimated_margin_inr),
        "margin_is_estimated": p.margin_is_estimated,
        "estimated_charges_inr": str(p.estimated_charges_inr),
        "reward_to_risk": str(p.reward_to_risk),
        "legs_payload": p.legs_payload,
        "analysis_snapshot": p.analysis_snapshot,
        "data_timestamp": p.data_timestamp.isoformat(),
        "expires_at": p.expires_at.isoformat(),
        "binding_hash": p.binding_hash,
        "status": p.status,
        "is_multi_leg": p.is_multi_leg,
        "trailing_sl_pct": str(p.trailing_sl_pct) if p.trailing_sl_pct is not None else None,
    }


@router.get("")
async def list_proposals(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(TradeProposal)
            .where(TradeProposal.user_id == current_user.id)
            .order_by(desc(TradeProposal.created_at))
            .limit(50)
        )
    ).all()
    return [_serialize_proposal(r) for r in rows]


@router.post("/proposals")
async def create_proposal_endpoint(
    payload: CreateProposalRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    p = await _svc().create_proposal(
        db,
        user_id=current_user.id,
        trading_symbol=payload.trading_symbol,
        strategy_code=payload.strategy_code,
        side=payload.side,
        order_type=payload.order_type,
        stop_loss_price=payload.stop_loss_price,
        target_price=payload.target_price,
        ttl_seconds=payload.ttl_seconds,
        legs_override=payload.legs,
        max_loss_per_lot_override=payload.max_loss_per_lot_inr,
        trailing_sl_pct=payload.trailing_sl_pct,
    )
    return _serialize_proposal(p)


@router.get("/{proposal_id}")
async def get_proposal_detail(
    proposal_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    p = await db.scalar(
        select(TradeProposal).where(TradeProposal.id == proposal_id, TradeProposal.user_id == current_user.id)
    )
    if p is None:
        raise NotFoundError("TradeProposal", str(proposal_id))
    approval = await db.scalar(select(TradeApproval).where(TradeApproval.proposal_id == p.id))
    data = _serialize_proposal(p)
    data["approval"] = (
        {
            "id": str(approval.id),
            "decision": approval.decision,
            "approved_at": approval.approved_at.isoformat(),
        }
        if approval
        else None
    )
    return data


@router.post("/{proposal_id}/approve")
async def approve_proposal(
    proposal_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: DecisionRequest | None = None,
) -> dict[str, Any]:
    approval = await _svc().approve_proposal(
        db,
        user_id=current_user.id,
        proposal_id=proposal_id,
        reason=payload.reason if payload else None,
    )
    return {
        "approval_id": str(approval.id),
        "proposal_id": str(approval.proposal_id),
        "decision": approval.decision,
        "bound_hash": approval.bound_hash,
        "approval_expires_at": approval.approval_expires_at.isoformat(),
    }


@router.post("/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: DecisionRequest | None = None,
) -> dict[str, Any]:
    approval = await _svc().reject_proposal(
        db,
        user_id=current_user.id,
        proposal_id=proposal_id,
        reason=(payload.reason if payload and payload.reason else "User rejected proposal"),
    )
    return {
        "approval_id": str(approval.id),
        "proposal_id": str(approval.proposal_id),
        "decision": approval.decision,
    }
