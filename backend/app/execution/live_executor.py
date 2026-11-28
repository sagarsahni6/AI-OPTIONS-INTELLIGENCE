from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter, BrokerOrderRequest, MarginLegRequest
from app.compliance.service import evaluate_live_compliance_gate
from app.core.config import TradingMode, get_settings
from app.core.exceptions import ConflictError, NotFoundError, SafetyViolationError
from app.core.time_utils import utc_now
from app.execution.approval_service import compute_proposal_binding_hash
from app.market_data.ingestion.service import MarketDataService
from app.models.trading import BrokerOrder, BrokerOrderEvent, TradeApproval, TradeProposal
from app.monitoring.metrics import order_submissions_total
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import get_or_create_risk_profile


class LiveOrderExecutor:
    """Executes ONLY explicitly approved, non-expired, hash-bound, compliance-verified proposals."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.broker = broker
        self.market_svc = MarketDataService(broker)

    async def execute_approved_proposal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        proposal_id: uuid.UUID,
        approval_id: uuid.UUID,
        idempotency_key: str,
    ) -> dict[str, Any]:
        settings = get_settings()

        # 1. Duplicate / idempotency check
        existing_order = await db.scalar(select(BrokerOrder).where(BrokerOrder.idempotency_key == idempotency_key))
        if existing_order is not None:
            raise ConflictError(
                f"Duplicate order blocked for idempotency_key '{idempotency_key}'",
                code="DUPLICATE_ORDER_IDEMPOTENCY",
            )

        # 2. Verify proposal and approval binding
        proposal = await db.scalar(
            select(TradeProposal).where(TradeProposal.id == proposal_id, TradeProposal.user_id == user_id)
        )
        if proposal is None:
            raise NotFoundError("TradeProposal", str(proposal_id))

        approval = await db.scalar(
            select(TradeApproval).where(
                TradeApproval.id == approval_id,
                TradeApproval.proposal_id == proposal.id,
                TradeApproval.user_id == user_id,
            )
        )
        if approval is None or approval.decision != "APPROVED":
            raise SafetyViolationError("Valid user approval record is mandatory", code="APPROVAL_MISSING")

        now = utc_now()
        if approval.approval_expires_at.replace(tzinfo=now.tzinfo) <= now:
            proposal.status = "EXPIRED"
            await db.commit()
            raise SafetyViolationError("Approval has expired before submission", code="APPROVAL_EXPIRED")

        recomputed_hash = compute_proposal_binding_hash(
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
        if recomputed_hash != approval.bound_hash or recomputed_hash != proposal.binding_hash:
            proposal.status = "INVALIDATED"
            await db.commit()
            raise SafetyViolationError("Approval hash mismatch; proposal invalidated", code="APPROVAL_TAMPERED")

        # 3. Regulatory compliance gate MUST pass before any live broker execution
        compliance_ok, blockers, _ = await evaluate_live_compliance_gate(db, user_id, settings)
        if not compliance_ok:
            order_submissions_total.labels("LIVE", "BLOCKED_COMPLIANCE").inc()
            raise SafetyViolationError(
                f"Live execution blocked by regulatory/safety gate: {'; '.join(blockers)}",
                code="COMPLIANCE_GATE_BLOCKED",
                details={"blockers": blockers},
            )

        # 4. Re-fetch current quote & margin and verify no material drift
        inst = await self.market_svc.get_instrument(db, proposal.trading_symbol)
        quote = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
        fresh_px = (quote.ask_price if proposal.side == "BUY" else quote.bid_price) or quote.ltp
        drift_pct = (
            abs(fresh_px - proposal.proposed_entry_price) / proposal.proposed_entry_price * Decimal("100")
            if proposal.proposed_entry_price > 0
            else Decimal("100")
        )
        if drift_pct > Decimal("5.00"):
            proposal.status = "INVALIDATED"
            await db.commit()
            raise SafetyViolationError(
                f"Price drifted {drift_pct:.2f}% since approval; proposal invalidated",
                code="MATERIAL_PRICE_DRIFT",
            )

        margin_est = await self.broker.get_margin(
            [
                MarginLegRequest(
                    exchange=inst.exchange,
                    token=inst.token,
                    trading_symbol=inst.trading_symbol,
                    side=proposal.side,
                    quantity=proposal.quantity,
                    price=fresh_px,
                )
            ]
        )
        funds = await self.broker.get_funds()
        profile = await get_or_create_risk_profile(db, user_id)

        risk_out = DeterministicRiskEngine().evaluate(
            profile,
            RiskEvaluationInput(
                user_id=user_id,
                execution_mode=TradingMode.LIVE_APPROVAL_REQUIRED.value,
                underlying_name=inst.underlying_name,
                trading_symbol=inst.trading_symbol,
                instrument_active=inst.is_active,
                is_eligible_fno=inst.is_eligible_fno,
                expiry_date=proposal.expiry_date,
                lot_size=inst.lot_size,
                freeze_quantity=inst.freeze_quantity,
                side=proposal.side,
                is_defined_risk=(proposal.side == "BUY"),
                is_multi_leg=False,
                entry_price=fresh_px,
                stop_loss_price=proposal.stop_loss_price,
                target_price=proposal.target_price,
                bid_price=quote.bid_price,
                ask_price=quote.ask_price,
                live_ltp=quote.ltp,
                quote_ts_utc=quote.quote_ts_utc,
                quote_provenance=quote.provenance.value,
                available_funds_inr=funds.net_available_inr,
                required_margin_per_lot_inr=margin_est.total_margin_inr,
                margin_is_estimated=margin_est.is_estimated,
                compliance_gate_passed=compliance_ok,
                proposal_id=proposal.id,
            ),
        )
        if not risk_out.passed:
            proposal.status = "INVALIDATED"
            await db.commit()
            raise SafetyViolationError(
                f"Final pre-trade risk check failed: {', '.join(risk_out.failed_rules)}",
                code="FINAL_RISK_FAILED",
                details={"failed_rules": risk_out.failed_rules},
            )

        order_tag = f"{settings.angel_order_tag_prefix}_{str(proposal.id)[:8]}"
        order_row = BrokerOrder(
            user_id=user_id,
            proposal_id=proposal.id,
            approval_id=approval.id,
            idempotency_key=idempotency_key,
            broker_name=self.broker.adapter_name,
            order_tag=order_tag,
            exchange=inst.exchange,
            trading_symbol=inst.trading_symbol,
            symbol_token=inst.token,
            side=proposal.side,
            order_type=proposal.order_type,
            quantity=proposal.quantity,
            limit_price=fresh_px if proposal.order_type == "LIMIT" else None,
            status="PENDING_SUBMIT",
        )
        db.add(order_row)
        await db.flush()

        res = await self.broker.place_order(
            BrokerOrderRequest(
                exchange=inst.exchange,
                trading_symbol=inst.trading_symbol,
                symbol_token=inst.token,
                side=proposal.side,
                order_type=proposal.order_type,
                quantity=proposal.quantity,
                price=fresh_px,
                order_tag=order_tag,
                idempotency_key=idempotency_key,
            )
        )
        order_row.broker_order_id = res.broker_order_id
        order_row.raw_response = res.raw_response
        if res.uncertain:
            order_row.status = "UNCERTAIN_RECONCILE"
        elif res.accepted:
            order_row.status = res.status
            proposal.status = "EXECUTED"
        else:
            order_row.status = "REJECTED"
            order_row.rejection_reason = res.message

        db.add(
            BrokerOrderEvent(
                broker_order_id_fk=order_row.id,
                event_type="SUBMIT_RESULT",
                status=order_row.status,
                payload={"broker_order_id": res.broker_order_id, "message": res.message},
            )
        )
        order_submissions_total.labels("LIVE", order_row.status).inc()
        await record_audit_log(
            db,
            action="LIVE_ORDER_SUBMITTED",
            resource_type="broker_order",
            actor_user_id=user_id,
            resource_id=str(order_row.id),
            details={"status": order_row.status, "broker_order_id": res.broker_order_id},
        )
        await db.commit()
        return {
            "order_id": str(order_row.id),
            "broker_order_id": order_row.broker_order_id,
            "status": order_row.status,
            "uncertain": res.uncertain,
            "message": res.message,
        }
