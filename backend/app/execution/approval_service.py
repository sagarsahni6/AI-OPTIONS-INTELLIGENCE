from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter
from app.core.config import get_settings
from app.core.exceptions import ConflictError, NotFoundError, SafetyViolationError
from app.core.time_utils import utc_now
from app.journal.service import record_journal_entry
from app.market_data.ingestion.service import MarketDataService
from app.models.strategy import StrategyVersion
from app.models.trading import TradeApproval, TradeProposal
from app.notifications.service import NotificationService, NotificationType
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import get_or_create_risk_profile
from app.strategies.registry import sync_strategy_catalog


def compute_proposal_binding_hash(
    *,
    proposal_id: uuid.UUID,
    underlying_name: str,
    trading_symbol: str,
    expiry_date: date,
    strike_price: Decimal,
    option_type: str,
    side: str,
    quantity: int,
    order_type: str,
    proposed_entry_price: Decimal,
    stop_loss_price: Decimal,
    target_price: Decimal,
    max_loss_inr: Decimal,
    strategy_version_id: uuid.UUID,
) -> str:
    canonical = {
        "proposal_id": str(proposal_id),
        "underlying_name": underlying_name,
        "trading_symbol": trading_symbol,
        "expiry_date": expiry_date.isoformat(),
        "strike_price": str(strike_price.quantize(Decimal("0.01"))),
        "option_type": option_type,
        "side": side,
        "quantity": quantity,
        "order_type": order_type,
        "proposed_entry_price": str(proposed_entry_price.quantize(Decimal("0.01"))),
        "stop_loss_price": str(stop_loss_price.quantize(Decimal("0.01"))),
        "target_price": str(target_price.quantize(Decimal("0.01"))),
        "max_loss_inr": str(max_loss_inr.quantize(Decimal("0.01"))),
        "strategy_version_id": str(strategy_version_id),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class ProposalApprovalService:
    """Manages immutable TradeProposals, cryptographic approval binding, and expiries."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.broker = broker
        self.market_svc = MarketDataService(broker)
        self.notifier = NotificationService()

    async def create_proposal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        trading_symbol: str,
        strategy_code: str = "LONG_CALL_MOMENTUM",
        side: str = "BUY",
        order_type: str = "LIMIT",
        stop_loss_price: Decimal | None = None,
        target_price: Decimal | None = None,
        ttl_seconds: int = 90,
        analysis_snapshot: dict[str, Any] | None = None,
    ) -> TradeProposal:
        settings = get_settings()
        versions = await sync_strategy_catalog(db)
        ver: StrategyVersion | None = versions.get(strategy_code)
        if ver is None:
            ver = next(iter(versions.values()))

        inst = await self.market_svc.get_instrument(db, trading_symbol)
        if inst.expiry_date is None or inst.strike_price is None or inst.option_type is None:
            raise SafetyViolationError("Proposal instrument must be a valid option contract")

        quote = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
        entry_px = (quote.ask_price if side == "BUY" else quote.bid_price) or quote.ltp
        sl_px = stop_loss_price or (entry_px * Decimal("0.97")).quantize(Decimal("0.05"))
        tgt_px = target_price or (entry_px * Decimal("1.10")).quantize(Decimal("0.05"))

        profile = await get_or_create_risk_profile(db, user_id)
        margin_per_lot = (entry_px * Decimal(inst.lot_size)).quantize(Decimal("0.01"))
        risk_out = DeterministicRiskEngine().evaluate(
            profile,
            RiskEvaluationInput(
                user_id=user_id,
                execution_mode=settings.trading_mode.value,
                underlying_name=inst.underlying_name,
                trading_symbol=inst.trading_symbol,
                instrument_active=inst.is_active,
                is_eligible_fno=inst.is_eligible_fno,
                expiry_date=inst.expiry_date,
                lot_size=inst.lot_size,
                freeze_quantity=inst.freeze_quantity,
                side=side,
                is_defined_risk=(side == "BUY"),
                is_multi_leg=False,
                entry_price=entry_px,
                stop_loss_price=sl_px,
                target_price=tgt_px,
                bid_price=quote.bid_price,
                ask_price=quote.ask_price,
                live_ltp=quote.ltp,
                quote_ts_utc=quote.quote_ts_utc,
                quote_provenance=quote.provenance.value,
                available_funds_inr=profile.capital_inr,
                required_margin_per_lot_inr=margin_per_lot,
                margin_is_estimated=True,
                compliance_gate_passed=(settings.trading_mode.value != "LIVE_APPROVAL_REQUIRED"),
            ),
        )
        if not risk_out.passed:
            raise SafetyViolationError(
                f"Cannot create proposal; risk checks failed: {', '.join(risk_out.failed_rules)}",
                code="PROPOSAL_RISK_REJECTED",
                details={"failed_rules": risk_out.failed_rules},
            )

        rr = (
            ((tgt_px - entry_px) / (entry_px - sl_px)).quantize(Decimal("0.01"))
            if entry_px > sl_px
            else Decimal("0.00")
        )
        prop_id = uuid.uuid4()
        now = utc_now()
        binding_hash = compute_proposal_binding_hash(
            proposal_id=prop_id,
            underlying_name=inst.underlying_name,
            trading_symbol=inst.trading_symbol,
            expiry_date=inst.expiry_date,
            strike_price=inst.strike_price,
            option_type=inst.option_type,
            side=side,
            quantity=risk_out.computed_quantity,
            order_type=order_type,
            proposed_entry_price=entry_px,
            stop_loss_price=sl_px,
            target_price=tgt_px,
            max_loss_inr=risk_out.computed_max_loss_inr,
            strategy_version_id=ver.id,
        )

        proposal = TradeProposal(
            id=prop_id,
            user_id=user_id,
            strategy_version_id=ver.id,
            execution_mode=settings.trading_mode.value,
            underlying_name=inst.underlying_name,
            trading_symbol=inst.trading_symbol,
            expiry_date=inst.expiry_date,
            strike_price=inst.strike_price,
            option_type=inst.option_type,
            side=side,
            quantity=risk_out.computed_quantity,
            order_type=order_type,
            proposed_entry_price=entry_px,
            stop_loss_price=sl_px,
            target_price=tgt_px,
            max_loss_inr=risk_out.computed_max_loss_inr,
            estimated_margin_inr=risk_out.computed_margin_inr,
            margin_is_estimated=risk_out.margin_is_estimated,
            estimated_charges_inr=Decimal("50.00"),
            reward_to_risk=rr,
            legs_payload=[
                {
                    "token": inst.token,
                    "trading_symbol": inst.trading_symbol,
                    "side": side,
                    "quantity": risk_out.computed_quantity,
                    "price": str(entry_px),
                }
            ],
            analysis_snapshot=analysis_snapshot or {"strategy_code": strategy_code},
            data_timestamp=quote.quote_ts_utc,
            expires_at=now + timedelta(seconds=ttl_seconds),
            binding_hash=binding_hash,
            status="PROPOSED",
        )
        db.add(proposal)
        await self.notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.TRADE_APPROVAL_PENDING,
            title="Trade Proposal Awaiting Approval",
            message=f"{side} {risk_out.computed_quantity} {inst.trading_symbol} @ ₹{entry_px}",
            dedup_key=f"proposal-{proposal.id}",
        )
        await record_audit_log(
            db,
            action="TRADE_PROPOSAL_CREATED",
            resource_type="trade_proposal",
            actor_user_id=user_id,
            resource_id=str(proposal.id),
            details={"symbol": inst.trading_symbol, "qty": risk_out.computed_quantity},
        )
        await db.commit()
        return proposal

    async def approve_proposal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        proposal_id: uuid.UUID,
        reason: str | None = None,
    ) -> TradeApproval:
        proposal = await db.scalar(
            select(TradeProposal).where(
                TradeProposal.id == proposal_id,
                TradeProposal.user_id == user_id,
            )
        )
        if proposal is None:
            raise NotFoundError("TradeProposal", str(proposal_id))
        if proposal.status != "PROPOSED":
            raise ConflictError(f"Proposal is already '{proposal.status}'", code="PROPOSAL_NOT_PENDING")

        now = utc_now()
        if proposal.expires_at.replace(tzinfo=now.tzinfo) <= now:
            proposal.status = "EXPIRED"
            await self.notifier.emit(
                db,
                user_id=user_id,
                event_type=NotificationType.APPROVAL_EXPIRED,
                severity="WARNING",
                title="Trade Approval Expired",
                message=f"Proposal {proposal.trading_symbol} expired before confirmation.",
                dedup_key=f"exp-{proposal.id}",
            )
            await db.commit()
            raise SafetyViolationError("Trade proposal has expired", code="APPROVAL_EXPIRED")

        expected_hash = compute_proposal_binding_hash(
            proposal_id=proposal.id,
            underlying_name=proposal.underlying_name,
            trading_symbol=proposal.trading_symbol,
            expiry_date=proposal.expiry_date,
            strike_price=proposal.strike_price,
            option_type=proposal.option_type,
            side=proposal.side,
            quantity=proposal.quantity,
            order_type=proposal.order_type,
            proposed_entry_price=proposal.proposed_entry_price,
            stop_loss_price=proposal.stop_loss_price,
            target_price=proposal.target_price,
            max_loss_inr=proposal.max_loss_inr,
            strategy_version_id=proposal.strategy_version_id,
        )
        if expected_hash != proposal.binding_hash:
            proposal.status = "INVALIDATED"
            await db.commit()
            raise SafetyViolationError("Proposal material terms tampered; approval invalidated", code="HASH_MISMATCH")

        approval = TradeApproval(
            proposal_id=proposal.id,
            user_id=user_id,
            decision="APPROVED",
            bound_hash=expected_hash,
            decision_reason=reason or "Explicit user approval",
            approved_at=now,
            approval_expires_at=proposal.expires_at,
        )
        proposal.status = "APPROVED"
        db.add(approval)
        await record_audit_log(
            db,
            action="TRADE_PROPOSAL_APPROVED",
            resource_type="trade_proposal",
            actor_user_id=user_id,
            resource_id=str(proposal.id),
            details={"bound_hash": expected_hash},
        )
        await db.commit()
        return approval

    async def reject_proposal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        proposal_id: uuid.UUID,
        reason: str = "User rejected proposal",
    ) -> TradeApproval:
        proposal = await db.scalar(
            select(TradeProposal).where(
                TradeProposal.id == proposal_id,
                TradeProposal.user_id == user_id,
            )
        )
        if proposal is None:
            raise NotFoundError("TradeProposal", str(proposal_id))
        if proposal.status != "PROPOSED":
            raise ConflictError(f"Proposal is already '{proposal.status}'")

        now = utc_now()
        approval = TradeApproval(
            proposal_id=proposal.id,
            user_id=user_id,
            decision="REJECTED",
            bound_hash=proposal.binding_hash,
            decision_reason=reason,
            approved_at=now,
            approval_expires_at=proposal.expires_at,
        )
        proposal.status = "REJECTED"
        db.add(approval)
        await record_journal_entry(
            db,
            user_id=user_id,
            execution_mode="REJECTED",
            underlying_name=proposal.underlying_name,
            trading_symbol=proposal.trading_symbol,
            strategy_code=str(proposal.analysis_snapshot.get("strategy_code", "PROPOSAL")),
            market_regime="PROPOSAL_REVIEW",
            outcome_status="REJECTED",
            proposal_id=proposal.id,
            notes=reason,
        )
        await record_audit_log(
            db,
            action="TRADE_PROPOSAL_REJECTED",
            resource_type="trade_proposal",
            actor_user_id=user_id,
            resource_id=str(proposal.id),
            details={"reason": reason},
        )
        await db.commit()
        return approval
