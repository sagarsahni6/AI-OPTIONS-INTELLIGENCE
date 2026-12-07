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
from app.core.time_utils import IST, utc_now
from app.execution.approval_service import compute_proposal_binding_hash
from app.execution.smart_executor import SmartLimitChaseConfig, execute_with_smart_limit_chase
from app.market_data.ingestion.service import MarketDataService
from app.models.risk import DailyRiskSnapshot
from app.models.trading import BrokerOrder, BrokerOrderEvent, TradeApproval, TradeProposal
from app.monitoring.metrics import order_submissions_total
from app.notifications.service import NotificationService, NotificationType
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import count_open_baskets, get_or_create_risk_profile, list_open_symbols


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
            legs_payload=proposal.legs_payload if proposal.is_multi_leg else None,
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
        if proposal.is_multi_leg and proposal.legs_payload:
            for leg in proposal.legs_payload:
                leg_inst = await self.market_svc.get_instrument(db, str(leg["trading_symbol"]))
                leg_q = await self.broker.get_quote(leg_inst.exchange, leg_inst.token, leg_inst.trading_symbol)
                leg_side = str(leg["side"]).upper()
                leg_fresh = (leg_q.ask_price if leg_side == "BUY" else leg_q.bid_price) or leg_q.ltp
                leg_saved = Decimal(str(leg["price"]))
                leg_drift = (
                    abs(leg_fresh - leg_saved) / leg_saved * Decimal("100") if leg_saved > 0 else Decimal("0")
                )
                if leg_drift > Decimal("5.00"):
                    proposal.status = "INVALIDATED"
                    await db.commit()
                    raise SafetyViolationError(
                        f"Leg {leg_inst.trading_symbol} drifted {leg_drift:.2f}% since approval",
                        code="MATERIAL_PRICE_DRIFT",
                    )
        else:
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

        margin_legs = [
            MarginLegRequest(
                exchange=str(leg.get("exchange") or inst.exchange),
                token=str(leg.get("token") or inst.token),
                trading_symbol=str(leg.get("trading_symbol") or inst.trading_symbol),
                side=str(leg.get("side") or proposal.side),
                quantity=int(leg.get("quantity") or proposal.quantity),
                price=Decimal(str(leg.get("price") or fresh_px)),
                product_type=proposal.product_type or "INTRADAY",
            )
            for leg in (proposal.legs_payload or [])
        ] or [
            MarginLegRequest(
                exchange=inst.exchange,
                token=inst.token,
                trading_symbol=inst.trading_symbol,
                side=proposal.side,
                quantity=proposal.quantity,
                price=fresh_px,
                product_type=proposal.product_type or "INTRADAY",
            )
        ]
        margin_est = await self.broker.get_margin(margin_legs)
        funds = await self.broker.get_funds()
        profile = await get_or_create_risk_profile(db, user_id)
        today_ist = utc_now().astimezone(IST).date()
        daily_snap = await db.scalar(
            select(DailyRiskSnapshot).where(
                DailyRiskSnapshot.user_id == user_id,
                DailyRiskSnapshot.trading_date == today_ist,
                DailyRiskSnapshot.execution_mode == "LIVE",
            )
        )
        open_baskets_count = await count_open_baskets(db, user_id=user_id, execution_mode="LIVE")
        open_symbols = await list_open_symbols(db, user_id=user_id, execution_mode="LIVE")

        lots_count = max(1, proposal.quantity // max(1, inst.lot_size))
        margin_per_lot = (margin_est.total_margin_inr / Decimal(lots_count)).quantize(Decimal("0.01"))
        is_multi_leg = len(proposal.legs_payload or []) > 1
        max_loss_per_lot = (proposal.max_loss_inr / Decimal(lots_count)).quantize(Decimal("0.01"))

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
                is_defined_risk=(proposal.side == "BUY" or is_multi_leg),
                is_multi_leg=is_multi_leg,
                entry_price=fresh_px,
                stop_loss_price=proposal.stop_loss_price,
                target_price=proposal.target_price,
                bid_price=quote.bid_price,
                ask_price=quote.ask_price,
                live_ltp=quote.ltp,
                quote_ts_utc=quote.quote_ts_utc,
                quote_provenance=quote.provenance.value,
                available_funds_inr=funds.net_available_inr,
                required_margin_per_lot_inr=margin_per_lot,
                margin_is_estimated=margin_est.is_estimated,
                max_loss_per_lot_override_inr=max_loss_per_lot if is_multi_leg else None,
                open_positions_count=open_baskets_count,
                open_symbols=open_symbols,
                today_realized_pnl_inr=daily_snap.realized_pnl_inr if daily_snap else Decimal("0.00"),
                consecutive_losses=daily_snap.consecutive_losses if daily_snap else 0,
                daily_lockout=daily_snap.daily_lockout_triggered if daily_snap else False,
                weekly_lockout=daily_snap.weekly_lockout_triggered if daily_snap else False,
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

        # 5. Execute single-leg OR buy-first hedged multi-leg basket
        order_tag = f"{settings.angel_order_tag_prefix}_{str(proposal.id)[:8]}"
        if is_multi_leg and proposal.legs_payload:
            # Always place BUY (protective hedge) legs first before SELL legs for margin & safety
            ordered_legs = sorted(
                proposal.legs_payload,
                key=lambda leg: 0 if str(leg.get("side", "")).upper() == "BUY" else 1,
            )
            basket_id = uuid.uuid4()
            leg_results: list[dict[str, Any]] = []
            aborted = False
            for idx, leg in enumerate(ordered_legs):
                leg_sym = str(leg["trading_symbol"])
                leg_inst = await self.market_svc.get_instrument(db, leg_sym)
                leg_quote = await self.broker.get_quote(leg_inst.exchange, leg_inst.token, leg_inst.trading_symbol)
                leg_side = str(leg["side"]).upper()
                leg_px = (leg_quote.ask_price if leg_side == "BUY" else leg_quote.bid_price) or leg_quote.ltp
                leg_qty = int(leg["quantity"])
                leg_idem = f"{idempotency_key}-leg-{idx}" if idx > 0 else idempotency_key
                is_fno_swing = (
                    proposal.holding_mode == "SWING"
                    and leg_inst.exchange in {"NFO", "BFO"}
                )
                leg_product = proposal.product_type or (
                    "CARRYFORWARD" if is_fno_swing else "INTRADAY"
                )
                leg_row = BrokerOrder(
                    user_id=user_id,
                    proposal_id=proposal.id,
                    approval_id=approval.id,
                    basket_id=basket_id,
                    leg_index=idx,
                    idempotency_key=leg_idem,
                    broker_name=self.broker.adapter_name,
                    order_tag=f"{order_tag[:16]}L{idx}",
                    exchange=leg_inst.exchange,
                    trading_symbol=leg_inst.trading_symbol,
                    symbol_token=leg_inst.token,
                    side=leg_side,
                    order_type=proposal.order_type,
                    product_type=leg_product,
                    quantity=leg_qty,
                    limit_price=leg_px if proposal.order_type == "LIMIT" else None,
                    status="PENDING_SUBMIT",
                )
                db.add(leg_row)
                await db.flush()

                res = await self.broker.place_order(
                    BrokerOrderRequest(
                        exchange=leg_inst.exchange,
                        trading_symbol=leg_inst.trading_symbol,
                        symbol_token=leg_inst.token,
                        side=leg_side,
                        order_type=proposal.order_type,
                        product_type=leg_product,
                        quantity=leg_qty,
                        price=leg_px,
                        order_tag=leg_row.order_tag,
                        idempotency_key=leg_idem,
                    )
                )
                leg_row.broker_order_id = res.broker_order_id
                leg_row.raw_response = res.raw_response
                leg_row.status = (
                    "UNCERTAIN_RECONCILE"
                    if res.uncertain
                    else (res.status if res.accepted else "REJECTED")
                )
                if not res.accepted and not res.uncertain:
                    leg_row.rejection_reason = res.message
                db.add(
                    BrokerOrderEvent(
                        broker_order_id_fk=leg_row.id,
                        event_type="SUBMIT_RESULT",
                        status=leg_row.status,
                        payload={"broker_order_id": res.broker_order_id, "message": res.message, "leg_index": idx},
                    )
                )
                leg_results.append(
                    {
                        "order_id": str(leg_row.id),
                        "trading_symbol": leg_inst.trading_symbol,
                        "side": leg_side,
                        "status": leg_row.status,
                        "broker_order_id": res.broker_order_id,
                    }
                )
                # Abort remaining SELL legs immediately if a BUY hedge leg did not accept
                if leg_side == "BUY" and not res.accepted:
                    aborted = True
                    break

            proposal.status = "PARTIAL_ABORTED" if aborted else "EXECUTED"
            order_submissions_total.labels("LIVE", proposal.status).inc()
            if aborted:
                await NotificationService().emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.ORDER_REJECTED,
                    severity="CRITICAL",
                    title=f"Live Basket Aborted: {proposal.underlying_name}",
                    message="BUY hedge leg failed; remaining SELL legs blocked safely before submission.",
                    dedup_key=f"live-abort-{proposal.id}",
                    payload={"proposal_id": str(proposal.id), "basket_id": str(basket_id)},
                )
            await record_audit_log(
                db,
                action="LIVE_BASKET_SUBMITTED",
                resource_type="broker_order",
                actor_user_id=user_id,
                resource_id=str(basket_id),
                details={"aborted": aborted, "legs": leg_results},
            )
            await db.commit()
            return {
                "basket_id": str(basket_id),
                "is_multi_leg": True,
                "status": proposal.status,
                "aborted": aborted,
                "legs": leg_results,
                "uncertain": any(item["status"] == "UNCERTAIN_RECONCILE" for item in leg_results),
            }

        single_product = proposal.product_type or (
            "CARRYFORWARD" if proposal.holding_mode == "SWING" and inst.exchange in {"NFO", "BFO"} else "INTRADAY"
        )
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
            product_type=single_product,
            quantity=proposal.quantity,
            limit_price=fresh_px if proposal.order_type == "LIMIT" else None,
            status="PENDING_SUBMIT",
        )
        db.add(order_row)
        await db.flush()

        order_req = BrokerOrderRequest(
            exchange=inst.exchange,
            trading_symbol=inst.trading_symbol,
            symbol_token=inst.token,
            side=proposal.side,
            order_type=proposal.order_type,
            product_type=single_product,
            quantity=proposal.quantity,
            price=fresh_px,
            order_tag=order_tag,
            idempotency_key=idempotency_key,
        )
        res, chase_meta = await execute_with_smart_limit_chase(
            self.broker,
            order_req,
            quote=quote,
            config=SmartLimitChaseConfig(enabled=bool(settings.smart_limit_chase_enabled)),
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
                payload={"broker_order_id": res.broker_order_id, "message": res.message, **chase_meta},
            )
        )
        order_submissions_total.labels("LIVE", order_row.status).inc()
        await record_audit_log(
            db,
            action="LIVE_ORDER_SUBMITTED",
            resource_type="broker_order",
            actor_user_id=user_id,
            resource_id=str(order_row.id),
            details={"status": order_row.status, "broker_order_id": res.broker_order_id, "chase": chase_meta},
        )
        await db.commit()
        return {
            "order_id": str(order_row.id),
            "broker_order_id": order_row.broker_order_id,
            "status": order_row.status,
            "uncertain": res.uncertain,
            "message": res.message,
            "smart_chase": chase_meta,
        }
