from __future__ import annotations

import re
import uuid
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.auth.dependencies import get_current_user, require_fresh_mfa, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.core.exceptions import NotFoundError
from app.database.session import get_db_session
from app.execution.approval_service import ProposalApprovalService
from app.models.trading import TradeApproval, TradeProposal
from app.models.user import User

router = APIRouter(prefix="/approvals", tags=["Approvals"])


class ProposalLegRequest(BaseModel):
    """Typed proposal leg (H-18): server lot size is authoritative;
    any client-sent lot_size/extra fields are ignored."""

    model_config = ConfigDict(extra="ignore")

    trading_symbol: str = Field(min_length=2, max_length=128)
    side: str = Field(pattern=r"^(BUY|SELL)$")
    ratio: int | None = Field(default=None, ge=1, le=4)
    lots: int | None = Field(default=None, ge=1, le=4)
    quantity: int | None = Field(default=None, ge=1)


class CreateProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trading_symbol: str = Field(min_length=2, max_length=128)
    strategy_code: str = Field(default="LONG_CALL_MOMENTUM")
    side: str = Field(default="BUY", pattern=r"^(BUY|SELL)$")
    order_type: str = Field(default="LIMIT", pattern=r"^(MARKET|LIMIT)$")
    stop_loss_price: Decimal | None = None
    target_price: Decimal | None = None
    ttl_seconds: int = Field(default=90, ge=15, le=300)
    legs: list[ProposalLegRequest] | None = None
    trailing_sl_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("50"))


class DecisionRequest(BaseModel):
    reason: str | None = None


def _svc() -> ProposalApprovalService:
    return ProposalApprovalService(get_broker_adapter())


def _parse_leg_option_spec(leg: dict[str, Any], default_opt: str, default_strike: Decimal) -> OptionLegSpec | None:
    sym = str(leg.get("trading_symbol") or "").upper()
    opt = str(leg.get("option_type") or "").upper()
    if opt not in {"CE", "PE"}:
        if sym.endswith("CE"):
            opt = "CE"
        elif sym.endswith("PE"):
            opt = "PE"
        elif default_opt in {"CE", "PE"}:
            opt = default_opt
        else:
            return None

    strike_raw = leg.get("strike_price") or leg.get("strike")
    if strike_raw is None and sym:
        m = re.search(r"(\d+(?:\.\d+)?)(CE|PE)$", sym)
        if m:
            strike_raw = m.group(1)
    strike_val = Decimal(str(strike_raw)) if strike_raw is not None else default_strike
    if strike_val <= Decimal("0"):
        return None
    return OptionLegSpec(
        option_type=opt,
        side=str(leg.get("side") or "BUY").upper(),
        strike=strike_val,
        premium=Decimal(str(leg.get("price") or leg.get("premium") or "0.05")),
        quantity=max(1, int(leg.get("quantity") or 1)),
    )


def _build_mobile_review_summary(p: TradeProposal) -> dict[str, Any]:
    snap = dict(p.analysis_snapshot or {})
    specs: list[OptionLegSpec] = []
    for raw_leg in p.legs_payload or []:
        if isinstance(raw_leg, dict):
            parsed = _parse_leg_option_spec(raw_leg, p.option_type, p.strike_price)
            if parsed is not None:
                specs.append(parsed)
    if not specs and p.option_type in {"CE", "PE"} and p.strike_price > Decimal("0"):
        specs.append(
            OptionLegSpec(
                option_type=p.option_type,
                side=p.side,
                strike=p.strike_price,
                premium=p.proposed_entry_price,
                quantity=p.quantity,
            )
        )

    breakevens: list[str] = []
    max_profit_str: str | None = None
    payoff_curve: list[dict[str, Any]] = []
    if specs:
        summary = analyze_strategy_payoff(specs, estimated_charges_inr=p.estimated_charges_inr)
        breakevens = [str(b) for b in summary.breakevens]
        max_profit_str = str(summary.max_profit_inr) if summary.max_profit_inr is not None else None
        strikes = sorted({float(s.strike) for s in specs})
        center = sum(strikes) / len(strikes)
        span = max(center * 0.05, 100.0)
        lo, hi = max(1.0, center - span), center + span
        step = (hi - lo) / 10.0
        for i in range(11):
            spot_pt = Decimal(str(round(lo + i * step, 2)))
            pnl = -summary.net_debit_or_credit_inr - p.estimated_charges_inr
            for sp in specs:
                intrinsic = (
                    max(Decimal("0"), spot_pt - sp.strike)
                    if sp.option_type == "CE"
                    else max(Decimal("0"), sp.strike - spot_pt)
                )
                pnl += intrinsic * Decimal(sp.quantity) if sp.side == "BUY" else -(intrinsic * Decimal(sp.quantity))
            payoff_curve.append({"spot": float(spot_pt), "pnl_inr": round(float(pnl), 2)})

    raw_ev = (
        snap.get("expected_value_inr")
        if snap.get("expected_value_inr") is not None
        else snap.get("surface_managed_ev_inr")
    )
    # Honest display: never fabricate expectancy from assumed win
    # probabilities. Missing EV renders as unavailable (null), not a number.
    net_exp = Decimal(str(raw_ev)).quantize(Decimal("0.01")) if raw_ev is not None else None

    exp_ratio = (
        round(float(net_exp / p.max_loss_inr), 3)
        if (net_exp is not None and p.max_loss_inr > Decimal("0"))
        else None
    )
    return {
        "max_loss_inr": str(p.max_loss_inr),
        "max_profit_inr": max_profit_str,
        "net_expectancy_inr": str(net_exp) if net_exp is not None else None,
        "expectancy_to_max_loss_ratio": exp_ratio,
        "breakevens": breakevens,
        "payoff_preview": payoff_curve,
        "requires_mfa_step_up": True,
    }


def _adjustment_block(p: TradeProposal) -> dict[str, Any] | None:
    """Structured condor-roll facts for the approval card, or null.

    Proposals staged with structured facts return them verbatim. Legacy
    adjustment proposals (staged before structured facts existed) return the
    known rule/basket with honest nulls for everything else. Non-adjustment
    proposals return null.
    """
    snap = dict(p.analysis_snapshot or {})
    stored = snap.get("adjustment")
    if isinstance(stored, dict) and stored:
        return stored
    rule = str(snap.get("adjustment_rule") or "").upper()
    if rule != "ROLL_TESTED_SIDE":
        return None
    return {
        "rule": rule,
        "basket_id": snap.get("source_basket_id"),
        "tested_strike": None,
        "tested_option_type": None,
        "tested_trading_symbol": None,
        "short_delta": None,
        "roll_credit_inr": None,
        "original_credit_inr": None,
        "max_loss_before_inr": None,
        "max_loss_after_inr": None,
        "rolls_used": None,
        "max_rolls": 1,
        "new_strikes": None,
        "new_trading_symbols": None,
        "trigger_reason": snap.get("trigger_reason"),
    }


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
        "adjustment": _adjustment_block(p),
        "mobile_review": _build_mobile_review_summary(p),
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
        legs_override=[leg.model_dump() for leg in payload.legs] if payload.legs else None,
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
    current_user: Annotated[User, Depends(require_fresh_mfa(UserRole.ADMIN, UserRole.TRADER))],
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
    current_user: Annotated[User, Depends(require_fresh_mfa(UserRole.ADMIN, UserRole.TRADER))],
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
