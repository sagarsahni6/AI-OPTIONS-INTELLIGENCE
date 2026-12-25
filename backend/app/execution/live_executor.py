from __future__ import annotations

import asyncio
import contextlib
import uuid
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import delete, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.audit.service import record_audit_log
from app.brokers.base import (
    BrokerAdapter,
    BrokerOrderRequest,
    BrokerOrderResult,
    MarginLegRequest,
    normalize_broker_order_status,
)
from app.brokers.factory import assert_primed_credential_user, get_broker_adapter, prime_broker_credentials_from_db
from app.compliance.service import evaluate_live_compliance_gate
from app.core.config import TradingMode, get_settings
from app.core.exceptions import BrokerError, ConflictError, NotFoundError, SafetyViolationError
from app.core.locks import release_lease, try_acquire_lease
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.execution.approval_service import compute_proposal_binding_hash, execution_snapshot_subset
from app.execution.smart_executor import (
    MarketableLimitExitConfig,
    SmartLimitChaseConfig,
    compute_arrival_mid,
    execute_marketable_limit_exit,
    execute_with_smart_limit_chase,
    resolve_protection_band_pct,
)
from app.intel.service import is_event_risk_active
from app.market_data.ingestion.service import MarketDataService
from app.market_data.quality.scoring import compute_symbol_data_quality
from app.models.trading import (
    BrokerOrder,
    BrokerOrderEvent,
    ExecutionIdempotencyClaim,
    Position,
    TradeApproval,
    TradeProposal,
)
from app.monitoring.metrics import order_submissions_total
from app.notifications.service import NotificationService, NotificationType
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import count_open_baskets, get_or_create_risk_profile, list_open_symbols
from app.risk.portfolio_guard import get_correlation_matrix_safe
from app.risk.profit_gates import (
    apply_due_risk_limit_updates,
    assert_scalp_shadow_gate,
    classify_strategy_sleeve,
    compute_strategy_expectancy_stats,
    evaluate_short_vol_event_blackout,
    is_short_vol_strategy,
)
from app.risk.state import compute_live_risk_state, compute_stress_loss_per_lot
from app.strategies.promotion import assert_strategy_live_eligible
from app.strategies.scaling_ladder import resolve_live_ladder_lot_cap, trigger_safety_incident_live_lock
from app.websocket.hub import publish_order_update

logger = get_logger(__name__)

_FILLED_STATUSES = {"COMPLETE", "FILLED", "EXECUTED"}
_TERMINAL_FAILURE_STATUSES = {"REJECTED", "CANCELLED"}


def _round_to_tick(price: Decimal, tick: Decimal = Decimal("0.05")) -> Decimal:
    return ((price / tick).quantize(Decimal("1")) * tick).quantize(Decimal("0.01"))


class LiveOrderExecutor:
    """Executes ONLY explicitly approved, non-expired, hash-bound, compliance-verified proposals."""

    def __init__(
        self,
        broker: BrokerAdapter,
        *,
        hedge_poll_attempts: int = 8,
        hedge_poll_interval_s: float = 0.25,
    ) -> None:
        self.broker = broker
        self.market_svc = MarketDataService(broker)
        self.hedge_poll_attempts = max(1, hedge_poll_attempts)
        self.hedge_poll_interval_s = max(0.05, hedge_poll_interval_s)

    async def _poll_order_fill(
        self,
        broker_order_id: str | None,
        expected_qty: int,
        initial_status: str,
    ) -> tuple[str, int, Decimal | None]:
        """Poll broker order status until confirmed filled, rejected/cancelled, or poll budget exhausted."""
        if not broker_order_id:
            return initial_status, 0, None
        st_upper = normalize_broker_order_status(initial_status)
        for attempt in range(self.hedge_poll_attempts):
            try:
                st = await self.broker.get_order_status(broker_order_id)
            except Exception:
                st = None
            if st is not None:
                st_upper = normalize_broker_order_status(
                    st.status, filled_quantity=st.filled_quantity, quantity=st.quantity
                )
                if st_upper in _FILLED_STATUSES and st.filled_quantity >= expected_qty:
                    return st_upper, st.filled_quantity, st.average_price
                if st_upper in _TERMINAL_FAILURE_STATUSES:
                    return st_upper, st.filled_quantity, st.average_price
            if attempt < self.hedge_poll_attempts - 1:
                await asyncio.sleep(self.hedge_poll_interval_s)
        if st is not None:
            return (
                normalize_broker_order_status(
                    st.status, filled_quantity=st.filled_quantity, quantity=st.quantity
                ),
                st.filled_quantity,
                st.average_price,
            )
        return st_upper, 0, None

    async def _cancel_and_flatten_legs(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        proposal: TradeProposal,
        approval_id: uuid.UUID,
        basket_id: uuid.UUID,
        submitted_legs: list[dict[str, Any]],
        order_tag_base: str,
        server_idem_key: str,
    ) -> list[dict[str, Any]]:
        """Cancel any resting legs and flatten any partial/filled legs on basket failure.

        Hardened (H-15/H-14): every leg's cleanup is contained so one
        failure cannot abort cleanup of the remaining legs; cancels are
        polled to terminal before flatten sizing; a missing broker id
        is recovered by tag lookup; rejected flattens retry once with a
        wider band; any cleanup failure raises the safety lock.
        """
        cleanup_actions: list[dict[str, Any]] = []
        cleanup_failed = False
        settings = get_settings()
        poll_interval = 0.01 if settings.environment == "test" else 0.25

        for idx, info in enumerate(submitted_legs):
            order_row: BrokerOrder = info["order_row"]
            try:
                broker_oid = order_row.broker_order_id
                filled_qty = int(info.get("filled_qty") or 0)

                if not broker_oid:
                    # Recover by tag before assuming nothing filled (H-14).
                    with contextlib.suppress(Exception):
                        for item in await self.broker.get_order_book():
                            if item.order_tag == order_row.order_tag:
                                broker_oid = item.broker_order_id
                                order_row.broker_order_id = broker_oid
                                filled_qty = max(filled_qty, int(item.filled_quantity or 0))
                                break

                if broker_oid and normalize_broker_order_status(order_row.status) not in (
                    _FILLED_STATUSES | _TERMINAL_FAILURE_STATUSES
                ):
                    try:
                        c_res = await self.broker.cancel_order(broker_oid)
                        if c_res.accepted:
                            order_row.status = "CANCEL_REQUESTED"
                        # Poll to terminal: Angel cancels are async and
                        # fills can land after the first read (H-15).
                        for _attempt in range(8):
                            st = await self.broker.get_order_status(broker_oid)
                            if st is None:
                                break
                            filled_qty = max(filled_qty, int(st.filled_quantity or 0))
                            order_row.filled_quantity = filled_qty
                            norm = normalize_broker_order_status(
                                st.status, filled_quantity=st.filled_quantity, quantity=st.quantity
                            )
                            order_row.status = norm
                            if norm in _FILLED_STATUSES | _TERMINAL_FAILURE_STATUSES:
                                break
                            await asyncio.sleep(poll_interval)
                        else:
                            order_row.status = "UNCERTAIN_RECONCILE"
                            cleanup_failed = True
                            cleanup_actions.append(
                                {"leg_index": idx, "action": "CANCEL_UNCONFIRMED", "broker_order_id": broker_oid}
                            )
                    except (BrokerError, Exception) as exc:
                        order_row.status = "UNCERTAIN_RECONCILE"
                        cleanup_failed = True
                        cleanup_actions.append({"leg_index": idx, "action": "CANCEL_ERROR", "error": str(exc)})

                if filled_qty > 0:
                    close_side = "SELL" if order_row.side.upper() == "BUY" else "BUY"
                    leg_inst = None
                    with contextlib.suppress(Exception):
                        leg_inst = await self.market_svc.get_instrument(db, order_row.trading_symbol)
                    band_pct = resolve_protection_band_pct(
                        instrument_type=leg_inst.instrument_type if leg_inst else None,
                        exchange=order_row.exchange,
                        underlying_name=leg_inst.underlying_name if leg_inst else None,
                    )

                    flattened = False
                    for attempt in range(2):
                        flat_idem = f"{server_idem_key}-flatten-{idx}" + (f"-r{attempt}" if attempt else "")
                        flat_tag = f"{order_tag_base[:14]}FLT{idx}"[:20]
                        flat_row = BrokerOrder(
                            user_id=user_id,
                            proposal_id=proposal.id,
                            approval_id=approval_id,
                            basket_id=basket_id,
                            leg_index=idx,
                            idempotency_key=flat_idem,
                            broker_name=self.broker.adapter_name,
                            order_tag=flat_tag,
                            exchange=order_row.exchange,
                            trading_symbol=order_row.trading_symbol,
                            symbol_token=order_row.symbol_token,
                            side=close_side,
                            order_type="LIMIT",
                            product_type=order_row.product_type,
                            quantity=filled_qty,
                            limit_price=None,
                            arrival_mid_price=None,
                            status="PENDING_SUBMIT",
                            order_purpose="FLATTEN",
                        )
                        db.add(flat_row)
                        await db.commit()

                        quote_flatten = await self.broker.get_quote(
                            order_row.exchange, order_row.symbol_token, order_row.trading_symbol
                        )
                        close_px = (
                            (quote_flatten.bid_price if close_side == "SELL" else quote_flatten.ask_price)
                            or quote_flatten.ltp
                        )
                        if close_px <= Decimal("0"):
                            raise BrokerError(f"Flatten quote non-positive for {order_row.trading_symbol}")
                        flat_row.limit_price = close_px
                        flat_row.arrival_mid_price = compute_arrival_mid(quote_flatten, fallback=close_px)
                        await db.commit()

                        flat_cfg = MarketableLimitExitConfig(
                            band_pct=band_pct * (Decimal("2") if attempt else Decimal("1")),
                            max_steps=min(3, max(1, int(settings.marketable_limit_max_steps))),
                            max_duration_seconds=min(90.0, float(settings.marketable_limit_max_duration_seconds)),
                            step_interval_seconds=0.01 if settings.environment == "test" else None,
                        )
                        flat_meta: dict[str, Any] = {}
                        try:
                            f_res, flat_meta = await execute_marketable_limit_exit(
                                self.broker,
                                BrokerOrderRequest(
                                    exchange=order_row.exchange,
                                    trading_symbol=order_row.trading_symbol,
                                    symbol_token=order_row.symbol_token,
                                    side=close_side,
                                    order_type="LIMIT",
                                    product_type=order_row.product_type,
                                    duration="DAY",
                                    quantity=filled_qty,
                                    price=close_px,
                                    order_tag=flat_tag,
                                    idempotency_key=flat_idem,
                                ),
                                quote=quote_flatten,
                                config=flat_cfg,
                            )
                            if flat_meta.get("final_price"):
                                flat_row.limit_price = Decimal(str(flat_meta["final_price"]))
                        except (BrokerError, Exception) as exc:
                            f_res = BrokerOrderResult(
                                accepted=False, uncertain=True, status="UNCERTAIN", message=str(exc)
                            )
                            flat_meta = {"steps": []}
                        flat_row.broker_order_id = f_res.broker_order_id
                        flat_row.raw_response = f_res.raw_response
                        flat_row.status = (
                            "UNCERTAIN_RECONCILE"
                            if f_res.uncertain
                            else (normalize_broker_order_status(f_res.status) if f_res.accepted else "REJECTED")
                        )
                        if not f_res.accepted and not f_res.uncertain:
                            flat_row.rejection_reason = f_res.message
                        for step_entry in flat_meta.get("steps", []):
                            db.add(
                                BrokerOrderEvent(
                                    broker_order_id_fk=flat_row.id,
                                    event_type="MARKETABLE_LIMIT_STEP",
                                    status=str(step_entry.get("status") or flat_row.status),
                                    payload=step_entry,
                                )
                            )
                        cleanup_actions.append(
                            {
                                "leg_index": idx,
                                "order_id": str(flat_row.id),
                                "trading_symbol": flat_row.trading_symbol,
                                "action": "FLATTEN",
                                "attempt": attempt + 1,
                                "side": close_side,
                                "order_type": "LIMIT",
                                "quantity": filled_qty,
                                "status": flat_row.status,
                                "broker_order_id": f_res.broker_order_id,
                                "marketable_limit": flat_meta,
                            }
                        )
                        await db.commit()
                        if f_res.accepted or f_res.uncertain:
                            flattened = True
                            break
                        # Definite rejection: retry once with wider band.
                    if not flattened:
                        cleanup_failed = True
                        cleanup_actions.append(
                            {
                                "leg_index": idx,
                                "action": "FLATTEN_REJECTED_ESCALATE",
                                "trading_symbol": order_row.trading_symbol,
                                "quantity": filled_qty,
                            }
                        )
                        await NotificationService().emit(
                            db,
                            user_id=user_id,
                            event_type=NotificationType.ORDER_REJECTED,
                            severity="CRITICAL",
                            title=f"Basket Flatten Rejected: {order_row.trading_symbol}",
                            message=(
                                f"Emergency flatten of {filled_qty} {order_row.trading_symbol} was rejected twice. "
                                "Manual intervention required."
                            ),
                            dedup_key=f"flatten-rejected-{proposal.id}-{idx}",
                        )
            except Exception as exc:  # noqa: BLE001 - cleanup must never abort remaining legs (H-15)
                cleanup_failed = True
                order_row.status = "UNCERTAIN_RECONCILE"
                cleanup_actions.append(
                    {
                        "leg_index": idx,
                        "action": "CLEANUP_ERROR",
                        "trading_symbol": order_row.trading_symbol,
                        "error": str(exc),
                    }
                )
                with contextlib.suppress(Exception):
                    await db.commit()

        if cleanup_failed:
            with contextlib.suppress(Exception):
                await trigger_safety_incident_live_lock(
                    db,
                    user_id=user_id,
                    incident_code="BASKET_CLEANUP_FAILED",
                    reason="Basket abort cleanup did not fully confirm cancels/flattens",
                    details={"proposal_id": str(proposal.id), "basket_id": str(basket_id)},
                )
                await db.commit()
        return cleanup_actions

    async def execute_approved_proposal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        proposal_id: uuid.UUID,
        approval_id: uuid.UUID,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        del idempotency_key  # Server always derives idempotency key from approval_id (C2)
        server_idem_key = f"approval-{approval_id}"

        # 1. Verify proposal and approval binding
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

        # H-19: bind the global broker session to the executing user.
        # Prime from this user's vault row and refuse execution when the
        # session was primed with another user's credentials.
        _primed = await prime_broker_credentials_from_db(db, user_id=user_id)
        assert_primed_credential_user(user_id)
        if _primed and getattr(self.broker, "adapter_name", "") in {"angel_one", "zerodha_kite"}:
            _fresh_broker = get_broker_adapter()
            if _fresh_broker is not self.broker:
                self.broker = _fresh_broker
                self.market_svc = MarketDataService(_fresh_broker)

        now = utc_now()
        if approval.approval_expires_at.replace(tzinfo=now.tzinfo) <= now:
            proposal.status = "EXPIRED"
            await db.commit()
            raise SafetyViolationError("Approval has expired before submission", code="APPROVAL_EXPIRED")

        # H-10: a proposal created for paper/shadow must never execute
        # live after a mode switch; execution mode is bound at creation.
        if proposal.execution_mode != TradingMode.LIVE_APPROVAL_REQUIRED.value:
            raise SafetyViolationError(
                f"Proposal execution_mode '{proposal.execution_mode}' is not live-eligible",
                code="EXECUTION_MODE_MISMATCH",
            )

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
            legs_payload=proposal.legs_payload,
            product_type=proposal.product_type,
            holding_mode=proposal.holding_mode,
            trailing_sl_pct=proposal.trailing_sl_pct,
            snapshot_subset=execution_snapshot_subset(proposal.analysis_snapshot),
        )
        if recomputed_hash != approval.bound_hash or recomputed_hash != proposal.binding_hash:
            proposal.status = "INVALIDATED"
            await db.commit()
            raise SafetyViolationError("Approval hash mismatch; proposal invalidated", code="APPROVAL_TAMPERED")

        # 2. Atomic CAS APPROVED -> EXECUTING + idempotency record in the same transaction BEFORE any broker call
        existing_claim = await db.scalar(
            select(ExecutionIdempotencyClaim).where(
                (ExecutionIdempotencyClaim.idempotency_key == server_idem_key)
                | (ExecutionIdempotencyClaim.proposal_id == proposal.id)
                | (ExecutionIdempotencyClaim.approval_id == approval.id)
            )
        )
        if existing_claim is not None or proposal.status != "APPROVED":
            raise ConflictError(
                f"Duplicate order blocked for approval '{approval_id}' (proposal status={proposal.status})",
                code="DUPLICATE_ORDER_IDEMPOTENCY",
            )

        cas_res = await db.execute(
            update(TradeProposal)
            .where(
                TradeProposal.id == proposal.id,
                TradeProposal.user_id == user_id,
                TradeProposal.status == "APPROVED",
            )
            .values(status="EXECUTING")
        )
        if cast("CursorResult[Any]", cas_res).rowcount != 1:
            await db.rollback()
            raise ConflictError(
                f"Duplicate execution blocked; proposal '{proposal_id}' already claimed",
                code="DUPLICATE_ORDER_IDEMPOTENCY",
            )
        claim = ExecutionIdempotencyClaim(
            idempotency_key=server_idem_key,
            user_id=user_id,
            proposal_id=proposal.id,
            approval_id=approval.id,
            status="CLAIMED",
        )
        db.add(claim)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictError(
                f"Duplicate order blocked for approval '{approval_id}'",
                code="DUPLICATE_ORDER_IDEMPOTENCY",
            ) from exc

        await db.refresh(proposal)

        # Serialize execution per user (H-09): the risk re-evaluation and
        # submission of one proposal must complete before another can
        # pass its own risk checks against stale exposure.
        lease_owner = uuid.uuid4().hex
        if not await try_acquire_lease(f"live-exec:{user_id}", lease_owner, ttl_seconds=600):
            await self._release_execution_claim(db, proposal=proposal, server_idem_key=server_idem_key)
            raise ConflictError(
                "Another live execution is in progress for this user; retry shortly",
                code="EXECUTION_IN_PROGRESS",
            )
        try:
            return await self._execute_claimed(
                db,
                user_id=user_id,
                proposal=proposal,
                approval=approval,
                claim=claim,
                server_idem_key=server_idem_key,
            )
        finally:
            await release_lease(f"live-exec:{user_id}", lease_owner)

    async def _release_execution_claim(
        self,
        db: AsyncSession,
        *,
        proposal: TradeProposal,
        server_idem_key: str,
    ) -> None:
        """Release the CAS claim and restore APPROVED (transient failure)."""
        await db.rollback()
        await db.execute(
            update(TradeProposal)
            .where(
                TradeProposal.id == proposal.id,
                TradeProposal.status == "EXECUTING",
            )
            .values(status="APPROVED")
        )
        await db.execute(
            delete(ExecutionIdempotencyClaim).where(
                ExecutionIdempotencyClaim.idempotency_key == server_idem_key
            )
        )
        await db.commit()

    async def _invalidate_claimed_proposal(
        self,
        db: AsyncSession,
        *,
        proposal: TradeProposal,
        claim: ExecutionIdempotencyClaim,
    ) -> None:
        proposal.status = "INVALIDATED"
        claim.status = "INVALIDATED"
        await db.commit()

    async def _execute_claimed(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        proposal: TradeProposal,
        approval: TradeApproval,
        claim: ExecutionIdempotencyClaim,
        server_idem_key: str,
    ) -> dict[str, Any]:
        settings = get_settings()
        # Pre-submit revalidation section: any transient failure here
        # (quote/margin/risk-state broker errors) must release the
        # claim instead of stranding the proposal in EXECUTING (H-07).
        # Permanent failures invalidate inside the section and commit
        # before raising, so they pass through untouched.
        try:
            # 3. Regulatory compliance gate MUST pass before any live broker execution; release claim if blocked
            compliance_ok, blockers, _ = await evaluate_live_compliance_gate(db, user_id, settings)
            if not compliance_ok:
                await db.execute(
                    update(TradeProposal)
                    .where(
                        TradeProposal.id == proposal.id,
                        TradeProposal.user_id == user_id,
                        TradeProposal.status == "EXECUTING",
                    )
                    .values(status="APPROVED")
                )
                await db.execute(
                    delete(ExecutionIdempotencyClaim).where(
                        ExecutionIdempotencyClaim.idempotency_key == server_idem_key
                    )
                )
                await db.commit()
                order_submissions_total.labels("LIVE", "BLOCKED_COMPLIANCE").inc()
                raise SafetyViolationError(
                    f"Live execution blocked by regulatory/safety gate: {'; '.join(blockers)}",
                    code="COMPLIANCE_GATE_BLOCKED",
                    details={"blockers": blockers},
                )

            if proposal.order_type.upper() in {"MARKET", "STOPLOSS_MARKET"}:
                await self._invalidate_claimed_proposal(db, proposal=proposal, claim=claim)
                raise SafetyViolationError(
                    f"Algo {proposal.order_type.upper()} orders are prohibited; use marketable LIMIT orders.",
                    code="ALGO_ORDER_TYPE_FORBIDDEN",
                )

            # 4. Re-fetch current quote, margin, live risk state and verify no material drift or sizing mismatch
            inst = await self.market_svc.get_instrument(db, proposal.trading_symbol)
            # H-10: re-run the promotion gate at execution time (it was
            # only checked at proposal creation, in live mode).
            _snap_for_promo = dict(proposal.analysis_snapshot or {})
            _promo_code = str(_snap_for_promo.get("strategy_code") or "") or None
            if _promo_code:
                try:
                    await assert_strategy_live_eligible(db, strategy_code=_promo_code)
                except SafetyViolationError:
                    await self._invalidate_claimed_proposal(db, proposal=proposal, claim=claim)
                    raise
            # M-30: hard CNC gate on the proposal path, regardless of caller.
            _proposal_product = (proposal.product_type or "INTRADAY").upper()
            if (inst.instrument_type == "EQ" or _proposal_product in {"DELIVERY", "CNC"}) and not (
                settings.equity_delivery_live_enabled
            ):
                await self._invalidate_claimed_proposal(db, proposal=proposal, claim=claim)
                raise SafetyViolationError(
                    "Live CNC/DELIVERY execution via proposals is disabled (EQUITY_DELIVERY_LIVE_ENABLED=false)",
                    code="CNC_LIVE_DISABLED",
                )
            quote = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
            fresh_px = (quote.ask_price if proposal.side == "BUY" else quote.bid_price) or quote.ltp

            is_multi_leg = bool(proposal.is_multi_leg and len(proposal.legs_payload or []) > 1)
            lots_count = max(1, proposal.quantity // max(1, inst.lot_size))
            prop_snap_pre = dict(proposal.analysis_snapshot or {})
            prop_strat_pre = str(prop_snap_pre.get("strategy_code") or "") or None
            try:
                ladder_cap = await resolve_live_ladder_lot_cap(
                    db,
                    strategy_code=prop_strat_pre,
                    user_id=user_id,
                    requested_lots=lots_count,
                )
            except SafetyViolationError:
                proposal.status = "INVALIDATED"
                claim.status = "INVALIDATED"
                await db.commit()
                raise
            unit_payoff_specs: list[OptionLegSpec] = []
            leg_inst_by_symbol: dict[str, Any] = {inst.trading_symbol: inst}

            if is_multi_leg and proposal.legs_payload:
                for leg in proposal.legs_payload:
                    leg_inst = await self.market_svc.get_instrument(db, str(leg["trading_symbol"]))
                    leg_inst_by_symbol[leg_inst.trading_symbol] = leg_inst
                    leg_q = await self.broker.get_quote(leg_inst.exchange, leg_inst.token, leg_inst.trading_symbol)
                    leg_side = str(leg["side"]).upper()
                    leg_fresh = (leg_q.ask_price if leg_side == "BUY" else leg_q.bid_price) or leg_q.ltp
                    leg_saved = Decimal(str(leg["price"]))
                    leg_drift = (
                        abs(leg_fresh - leg_saved) / leg_saved * Decimal("100") if leg_saved > 0 else Decimal("0")
                    )
                    if leg_drift > Decimal("5.00"):
                        proposal.status = "INVALIDATED"
                        claim.status = "INVALIDATED"
                        await db.commit()
                        raise SafetyViolationError(
                            f"Leg {leg_inst.trading_symbol} drifted {leg_drift:.2f}% since approval",
                            code="MATERIAL_PRICE_DRIFT",
                        )
                    if leg_inst.freeze_quantity and int(leg["quantity"]) > int(leg_inst.freeze_quantity):
                        proposal.status = "INVALIDATED"
                        claim.status = "INVALIDATED"
                        await db.commit()
                        raise SafetyViolationError(
                            f"Leg {leg_inst.trading_symbol} quantity {leg['quantity']} exceeds freeze quantity "
                            f"{leg_inst.freeze_quantity}",
                            code="LEG_FREEZE_QUANTITY_EXCEEDED",
                        )
                    raw_ratio = int(
                        leg.get("ratio") or (int(leg["quantity"]) // max(1, leg_inst.lot_size * lots_count))
                    )
                    leg_ratio = max(1, raw_ratio)
                    unit_qty = leg_inst.lot_size * leg_ratio
                    if leg_inst.strike_price is not None and leg_inst.option_type in {"CE", "PE"}:
                        unit_payoff_specs.append(
                            OptionLegSpec(
                                option_type=leg_inst.option_type,
                                side=leg_side,
                                strike=leg_inst.strike_price,
                                premium=leg_fresh,
                                quantity=unit_qty,
                            )
                        )
            else:
                drift_pct = (
                    abs(fresh_px - proposal.proposed_entry_price) / proposal.proposed_entry_price * Decimal("100")
                    if proposal.proposed_entry_price > 0
                    else Decimal("100")
                )
                if drift_pct > Decimal("5.00"):
                    proposal.status = "INVALIDATED"
                    claim.status = "INVALIDATED"
                    await db.commit()
                    raise SafetyViolationError(
                        f"Price drifted {drift_pct:.2f}% since approval; proposal invalidated",
                        code="MATERIAL_PRICE_DRIFT",
                    )

            spot_cache: dict[str, Decimal] = {}

            async def _get_spot(underlying: str) -> Decimal | None:
                key = underlying.strip().upper()
                if key in spot_cache:
                    return spot_cache[key]
                with contextlib.suppress(Exception):
                    s_inst = await self.market_svc.get_instrument(db, key)
                    s_q = await self.broker.get_quote(s_inst.exchange, s_inst.token, s_inst.trading_symbol)
                    if s_q.ltp > Decimal("0"):
                        spot_cache[key] = s_q.ltp
                        return s_q.ltp
                return None

            async def _require_spot(underlying: str) -> Decimal:
                # Fail closed (M-10/M-34): SELL margin/stress inputs must
                # never silently fall back to strike-as-spot. The outer
                # pre-submit handler releases the claim (transient).
                spot = await _get_spot(underlying)
                if spot is None:
                    raise BrokerError(
                        f"Underlying spot unavailable for {underlying}; SELL margin/stress cannot be computed safely"
                    )
                return spot

            margin_legs: list[MarginLegRequest] = []
            for leg in proposal.legs_payload or []:
                leg_sym_key = str(leg.get("trading_symbol") or inst.trading_symbol)
                li = leg_inst_by_symbol.get(leg_sym_key, inst)
                l_side = str(leg.get("side") or proposal.side)
                l_spot = await _require_spot(li.underlying_name) if l_side.upper() == "SELL" else None
                margin_legs.append(
                    MarginLegRequest(
                        exchange=str(leg.get("exchange") or li.exchange),
                        token=str(leg.get("token") or li.token),
                        trading_symbol=leg_sym_key,
                        side=l_side,
                        quantity=int(leg.get("quantity") or proposal.quantity),
                        price=Decimal(str(leg.get("price") or fresh_px)),
                        product_type=proposal.product_type or "INTRADAY",
                        underlying_name=li.underlying_name,
                        option_type=li.option_type,
                        expiry_date=li.expiry_date,
                        strike_price=li.strike_price,
                        spot_price=l_spot,
                    )
                )
            if not margin_legs:
                s_spot = await _require_spot(inst.underlying_name) if proposal.side.upper() == "SELL" else None
                margin_legs = [
                    MarginLegRequest(
                        exchange=inst.exchange,
                        token=inst.token,
                        trading_symbol=inst.trading_symbol,
                        side=proposal.side,
                        quantity=proposal.quantity,
                        price=fresh_px,
                        product_type=proposal.product_type or "INTRADAY",
                        underlying_name=inst.underlying_name,
                        option_type=inst.option_type,
                        expiry_date=inst.expiry_date,
                        strike_price=inst.strike_price,
                        spot_price=s_spot,
                    )
                ]
            margin_est = await self.broker.get_margin(margin_legs)
            profile = await get_or_create_risk_profile(db, user_id)
            risk_state = await compute_live_risk_state(
                db,
                broker=self.broker,
                user_id=user_id,
                execution_mode=TradingMode.LIVE_APPROVAL_REQUIRED.value,
                profile=profile,
                exclude_proposal_id=proposal.id,
            )
            open_baskets_count = await count_open_baskets(
                db, user_id=user_id, execution_mode="LIVE", exclude_proposal_id=proposal.id
            )
            open_symbols = await list_open_symbols(
                db, user_id=user_id, execution_mode="LIVE", exclude_proposal_id=proposal.id
            )
            # H-11: adjustments replace the source basket's exposure;
            # exclude it from duplicate/count/remaining-loss inputs
            # (post-adjustment portfolio view, mirroring creation).
            _src_basket_id = prop_snap_pre.get("source_basket_id")
            if _src_basket_id and prop_snap_pre.get("adjustment_rule"):
                with contextlib.suppress(ValueError):
                    _src_uuid = uuid.UUID(str(_src_basket_id))
                    _src_rows = (
                        await db.scalars(
                            select(Position).where(
                                Position.user_id == user_id,
                                Position.basket_id == _src_uuid,
                                Position.status.in_(["OPEN", "EXIT_PENDING", "EXIT_REJECTED"]),
                            )
                        )
                    ).all()
                    _src_symbols = {r.trading_symbol for r in _src_rows}
                    if _src_symbols:
                        open_symbols = [sym for sym in open_symbols if sym not in _src_symbols]
                        open_baskets_count = max(0, open_baskets_count - 1)
                        _adj_facts = prop_snap_pre.get("adjustment") or {}
                        _before_loss = _adj_facts.get("max_loss_before_inr")
                        if _before_loss is not None:
                            risk_state.open_remaining_max_loss_inr = max(
                                Decimal("0.00"),
                                risk_state.open_remaining_max_loss_inr - Decimal(str(_before_loss)),
                            )
                        risk_state.open_risk_items = [
                            item
                            for item in risk_state.open_risk_items
                            if str(item.get("basket_id") or "") != str(_src_basket_id)
                        ]
                        with contextlib.suppress(Exception):
                            _src_margin = await self.broker.get_margin(
                                [
                                    MarginLegRequest(
                                        exchange=r.exchange,
                                        trading_symbol=r.trading_symbol,
                                        token=r.symbol_token,
                                        side=str(r.side).upper(),
                                        quantity=int(r.quantity),
                                        price=Decimal(str(r.average_entry_price)),
                                        product_type=r.product_type or "INTRADAY",
                                    )
                                    for r in _src_rows
                                ]
                            )
                            risk_state.open_exposure_inr = max(
                                Decimal("0.00"),
                                risk_state.open_exposure_inr - _src_margin.total_margin_inr,
                            )
            event_active, _ = await is_event_risk_active(db, underlying_name=inst.underlying_name)
            dq = await compute_symbol_data_quality(
                db,
                instrument=inst,
                symbol=inst.trading_symbol,
                quote=quote,
                max_stale_ms=settings.market_data_stale_ms,
                max_spread_pct=profile.max_bid_ask_spread_pct,
            )

            margin_per_lot = (margin_est.total_margin_inr / Decimal(lots_count)).quantize(Decimal("0.01"))
            estimated_charges_per_lot = (
                (proposal.estimated_charges_inr / Decimal(lots_count)).quantize(Decimal("0.01"))
                if proposal.estimated_charges_inr > Decimal("0")
                else Decimal("40.00")
            )

            defined_risk = proposal.side == "BUY"
            per_lot_loss_internal: Decimal | None = None
            stress_loss_per_lot: Decimal | None = None

            if is_multi_leg and unit_payoff_specs:
                payoff = analyze_strategy_payoff(unit_payoff_specs, estimated_charges_inr=estimated_charges_per_lot)
                defined_risk = payoff.is_defined_risk
                per_lot_loss_internal = payoff.max_loss_inr if defined_risk else None
                if not defined_risk:
                    spot_px = await _require_spot(inst.underlying_name)
                    stress_loss_per_lot = compute_stress_loss_per_lot(
                        legs=unit_payoff_specs,
                        spot_price=spot_px,
                        estimated_charges_inr=estimated_charges_per_lot,
                    )
            elif proposal.side.upper() == "SELL" and inst.strike_price is not None and inst.option_type in {"CE", "PE"}:
                spot_px = await _require_spot(inst.underlying_name)
                stress_loss_per_lot = compute_stress_loss_per_lot(
                    legs=[
                        OptionLegSpec(
                            option_type=inst.option_type,
                            side="SELL",
                            strike=inst.strike_price,
                            premium=fresh_px,
                            quantity=inst.lot_size,
                        )
                    ],
                    spot_price=spot_px,
                    estimated_charges_inr=estimated_charges_per_lot,
                )

            await apply_due_risk_limit_updates(db, profile)
            prop_snap = dict(proposal.analysis_snapshot or {})
            prop_strat = str(prop_snap.get("strategy_code") or "") or None
            prop_short_vol = is_short_vol_strategy(
                strategy_code=prop_strat,
                side=proposal.side,
                is_defined_risk=defined_risk,
            )
            prop_sleeve = classify_strategy_sleeve(
                strategy_code=prop_strat,
                trading_style=proposal.holding_mode,
                is_short_vol=prop_short_vol,
            )
            sv_blackout, _ = await evaluate_short_vol_event_blackout(
                db,
                underlying_name=inst.underlying_name,
                is_short_vol=prop_short_vol,
                is_explicit_event_structure=bool(prop_snap.get("is_explicit_event_structure", False)),
                blackout_days=settings.short_vol_event_blackout_days,
            )
            corr_matrix = await get_correlation_matrix_safe(db, self.broker)
            measured_stats = (
                await compute_strategy_expectancy_stats(db, strategy_code=prop_strat, user_id=user_id)
                if prop_strat
                else None
            )
            raw_prop_ev = prop_snap.get("expected_value_inr")
            # L-09: measured journal expectancy outranks snapshot model
            # EV; backtest-only EV never satisfies LIVE R16.
            if (
                measured_stats is not None
                and measured_stats.sample_count >= 10
                and measured_stats.net_expectancy_inr is not None
            ):
                resolved_prop_ev = measured_stats.net_expectancy_inr
            elif raw_prop_ev is not None:
                resolved_prop_ev = Decimal(str(raw_prop_ev))
            else:
                resolved_prop_ev = None

            # H-16: scalp/0DTE shadow gate re-checked at execution.
            if prop_strat:
                try:
                    await assert_scalp_shadow_gate(
                        db,
                        user_id=user_id,
                        profile=profile,
                        strategy_code=prop_strat,
                        dte_days=max(0, (proposal.expiry_date - utc_now().date()).days),
                        equity_inr=risk_state.broker_equity_inr,
                    )
                except SafetyViolationError:
                    await self._invalidate_claimed_proposal(db, proposal=proposal, claim=claim)
                    raise

            # M-07: candidate Greeks per lot + measured RR/VIX for R18/Kelly.
            cand_delta = cand_gamma = cand_vega = cand_theta = 0.0
            try:
                from app.greeks.bsm import compute_option_greeks

                greek_specs: list[tuple[Any, str, Decimal, int]] = []
                if is_multi_leg and proposal.legs_payload:
                    for leg in proposal.legs_payload:
                        li_g = leg_inst_by_symbol.get(str(leg["trading_symbol"]), inst)
                        unit_qty_g = int(li_g.lot_size) * max(1, int(leg.get("ratio") or 1))
                        greek_specs.append((li_g, str(leg["side"]).upper(), Decimal(str(leg["price"])), unit_qty_g))
                elif inst.strike_price is not None and inst.option_type in {"CE", "PE"}:
                    greek_specs.append((inst, proposal.side, fresh_px, inst.lot_size))
                for li_g, side_g, px_g, qty_g in greek_specs:
                    if li_g.strike_price is None or li_g.option_type not in {"CE", "PE"}:
                        continue
                    spot_g = await _get_spot(li_g.underlying_name)
                    if spot_g is None:
                        continue
                    g = compute_option_greeks(
                        spot_price=spot_g,
                        strike_price=li_g.strike_price,
                        expiry_date=li_g.expiry_date or proposal.expiry_date,
                        option_type=li_g.option_type,
                        market_price=px_g,
                    )
                    sign = 1.0 if side_g == "BUY" else -1.0
                    cand_delta += float(g.delta) * sign * qty_g
                    cand_gamma += float(g.gamma) * sign * qty_g
                    cand_vega += float(g.vega_per_1pct) * sign * qty_g
                    cand_theta += float(g.theta_per_day) * sign * qty_g
            except Exception:
                cand_delta = cand_gamma = cand_vega = cand_theta = 0.0
            measured_rr: float | None = None
            if (
                measured_stats is not None
                and measured_stats.avg_win_inr is not None
                and measured_stats.avg_loss_inr is not None
                and measured_stats.avg_loss_inr > Decimal("0")
            ):
                measured_rr = float(measured_stats.avg_win_inr / measured_stats.avg_loss_inr)
            vix_raw = prop_snap.get("vix_level", prop_snap.get("vix"))
            vix_change_raw = prop_snap.get("vix_change_pct")
            raw_ivp = prop_snap.get("iv_percentile")
            resolved_ivp = Decimal(str(raw_ivp)) if raw_ivp is not None else None

            # H-11: mirror creation — size adjustments on post-adjustment
            # basket max loss per lot when facts carry it.
            _adj_after_loss = (prop_snap_pre.get("adjustment") or {}).get("max_loss_after_inr")
            _adj_fixed = prop_snap_pre.get("adjustment_fixed_lots")
            if _adj_after_loss is not None and _adj_fixed:
                _adj_per_lot = (Decimal(str(_adj_after_loss)) / Decimal(int(_adj_fixed))).quantize(Decimal("0.01"))
                if _adj_per_lot > Decimal("0"):
                    per_lot_loss_internal = max(per_lot_loss_internal or Decimal("0.00"), _adj_per_lot)
                    defined_risk = True
            if str(prop_snap_pre.get("adjustment_rule") or "").upper() == "TWO_X_CREDIT_LOSS":
                _close_debit = sum(
                    (
                        Decimal(str(leg.get("price") or "0")) * Decimal(int(leg.get("quantity") or 0))
                        * (Decimal("1") if str(leg.get("side") or "").upper() == "BUY" else Decimal("-1"))
                        for leg in (proposal.legs_payload or [])
                    ),
                    Decimal("0.00"),
                )
                per_lot_loss_internal = max(Decimal("1.00"), _close_debit).quantize(Decimal("0.01"))
                defined_risk = True
            risk_out = DeterministicRiskEngine().evaluate(
                profile,
                RiskEvaluationInput(
                    user_id=user_id,
                    execution_mode=TradingMode.LIVE_APPROVAL_REQUIRED.value,
                    underlying_name=inst.underlying_name,
                    trading_symbol=inst.trading_symbol,
                    instrument_active=inst.is_active,
                    is_eligible_fno=inst.is_eligible_fno,
                    is_equity_cash=(inst.instrument_type == "EQ"),
                    trading_style=proposal.holding_mode,
                    expiry_date=proposal.expiry_date,
                    lot_size=inst.lot_size,
                    freeze_quantity=inst.freeze_quantity,
                    side=proposal.side,
                    is_defined_risk=defined_risk,
                    is_multi_leg=is_multi_leg,
                    entry_price=fresh_px,
                    stop_loss_price=proposal.stop_loss_price,
                    target_price=proposal.target_price,
                    bid_price=quote.bid_price,
                    ask_price=quote.ask_price,
                    live_ltp=quote.ltp,
                    quote_ts_utc=quote.quote_ts_utc,
                    quote_provenance=quote.provenance.value,
                    available_funds_inr=risk_state.available_funds_inr,
                    broker_equity_inr=risk_state.broker_equity_inr,
                    required_margin_per_lot_inr=margin_per_lot,
                    margin_is_estimated=margin_est.is_estimated,
                    max_loss_per_lot_override_inr=per_lot_loss_internal,
                    stress_loss_per_lot_inr=stress_loss_per_lot,
                    estimated_charges_per_lot_inr=estimated_charges_per_lot,
                    open_positions_count=open_baskets_count,
                    open_exposure_inr=risk_state.open_exposure_inr,
                    open_remaining_max_loss_inr=risk_state.open_remaining_max_loss_inr,
                    open_symbols=open_symbols,
                    today_realized_pnl_inr=risk_state.today_realized_pnl_inr,
                    today_unrealized_pnl_inr=risk_state.today_unrealized_pnl_inr,
                    weekly_realized_pnl_inr=risk_state.weekly_realized_pnl_inr,
                    consecutive_losses=risk_state.consecutive_losses,
                    daily_lockout=risk_state.daily_lockout,
                    weekly_lockout=risk_state.weekly_lockout,
                    broker_healthy=risk_state.broker_healthy,
                    event_risk_active=event_active,
                    compliance_gate_passed=compliance_ok,
                    data_quality_score=dq.overall_score,
                    data_quality_issues=dq.issues,
                    require_data_quality_score=True,
                    proposal_id=proposal.id,
                    strategy_code=prop_strat,
                    strategy_sleeve=prop_sleeve,
                    is_short_vol=prop_short_vol,
                    short_vol_event_blackout=sv_blackout,
                    is_explicit_event_structure=bool(prop_snap.get("is_explicit_event_structure", False)),
                    iv_percentile=resolved_ivp,
                    iv_history_status=str(prop_snap.get("iv_history_status") or "") or None,
                    require_iv_regime_gate=(prop_short_vol or resolved_ivp is not None),
                    net_expectancy_per_lot_inr=resolved_prop_ev,
                    require_net_expectancy_gate=True,
                    open_risk_items=risk_state.open_risk_items,
                    portfolio_correlation_matrix=corr_matrix,
                    portfolio_net_delta=risk_state.net_delta,
                    portfolio_net_gamma=risk_state.net_gamma,
                    portfolio_net_vega=risk_state.net_vega,
                    portfolio_net_theta=risk_state.net_theta,
                    portfolio_spot_ref_price=risk_state.spot_ref_price,
                    require_portfolio_stress_gate=True,
                    measured_win_rate_pct=(
                        float(measured_stats.win_rate * 100)
                        if measured_stats is not None and measured_stats.win_rate is not None
                        else None
                    ),
                    measured_sample_count=(measured_stats.sample_count if measured_stats is not None else 0),
                    measured_reward_to_risk=measured_rr,
                    vix_level=(float(Decimal(str(vix_raw))) if vix_raw is not None else None),
                    vix_change_pct=(float(Decimal(str(vix_change_raw))) if vix_change_raw is not None else None),
                    candidate_net_delta_per_lot=cand_delta,
                    candidate_net_gamma_per_lot=cand_gamma,
                    candidate_net_vega_per_lot=cand_vega,
                    candidate_net_theta_per_lot=cand_theta,
                    enforce_drawdown_ladder=True,
                    enforce_0dte_cutoff=True,
                    enforce_phase4_caps=True,
                    ladder_max_lots=ladder_cap,
                fixed_lots=(int(_adj_fixed) if _adj_fixed else None),
                    live_safety_review_required=bool(getattr(profile, "live_safety_review_required", False)),
                    live_safety_incident_reason=getattr(profile, "live_safety_incident_reason", None),
                ),
            )
            if not risk_out.passed:
                proposal.status = "INVALIDATED"
                claim.status = "INVALIDATED"
                await db.commit()
                raise SafetyViolationError(
                    f"Final pre-trade risk check failed: {', '.join(risk_out.failed_rules)}",
                    code="FINAL_RISK_FAILED",
                    details={"failed_rules": risk_out.failed_rules},
                )

            if risk_out.computed_quantity != proposal.quantity:
                proposal.status = "INVALIDATED"
                claim.status = "INVALIDATED"
                await db.commit()
                raise SafetyViolationError(
                    f"Recomputed quantity {risk_out.computed_quantity} != approved quantity {proposal.quantity}",
                    code="QUANTITY_MISMATCH_INVALIDATED",
                )

        except Exception as exc:
            await db.rollback()
            await db.refresh(proposal)
            if proposal.status == "EXECUTING":
                if isinstance(exc, NotFoundError):
                    await self._invalidate_claimed_proposal(db, proposal=proposal, claim=claim)
                else:
                    await self._release_execution_claim(db, proposal=proposal, server_idem_key=server_idem_key)
            raise

        async def _assert_execution_still_valid() -> str | None:
            """Recheck kill switch + approval expiry mid-submission (H-10).

            Returns a block reason or None. The risk engine checked both
            once before submission; a chase sequence can run for minutes.
            """
            now_check = utc_now()
            if approval.approval_expires_at.replace(tzinfo=now_check.tzinfo) <= now_check:
                return "Approval expired during submission"
            await db.refresh(profile)
            if profile.kill_switch_active:
                return "Kill switch activated during submission"
            return None

        # 5. Execute single-leg OR buy-first hedged multi-leg basket (commit PENDING_SUBMIT before broker submission!)
        order_tag = f"{settings.angel_order_tag_prefix}_{str(proposal.id)[:8]}"
        if is_multi_leg and proposal.legs_payload:
            ordered_legs = sorted(
                proposal.legs_payload,
                key=lambda leg: 0 if str(leg.get("side", "")).upper() == "BUY" else 1,
            )
            buy_legs = [leg for leg in ordered_legs if str(leg.get("side", "")).upper() == "BUY"]
            sell_legs = [leg for leg in ordered_legs if str(leg.get("side", "")).upper() != "BUY"]

            # H-11: adjustment legs execute into the original basket
            # (no fragmentation) with ADJUSTMENT purpose.
            basket_id = uuid.uuid4()
            _exec_snap = dict(proposal.analysis_snapshot or {})
            _is_adjustment_exec = bool(_exec_snap.get("adjustment_rule")) and bool(_exec_snap.get("source_basket_id"))
            if _is_adjustment_exec:
                with contextlib.suppress(ValueError):
                    basket_id = uuid.UUID(str(_exec_snap["source_basket_id"]))
            _leg_purpose_exec = "ADJUSTMENT" if _is_adjustment_exec else "ENTRY"
            leg_results: list[dict[str, Any]] = []
            submitted_buy_records: list[dict[str, Any]] = []
            submitted_sell_records: list[dict[str, Any]] = []
            aborted = False
            abort_reason = ""
            abort_state: dict[str, str] = {}
            cleanup_actions: list[dict[str, Any]] = []

            chase_steps = max(1, min(3, int(settings.entry_chase_max_steps)))
            chase_dur_s = float(settings.entry_chase_max_duration_seconds)
            chase_interval_ms = 10 if settings.environment == "test" else int(
                (chase_dur_s / float(max(1, chase_steps - 1))) * 1000
            )
            chase_cfg = SmartLimitChaseConfig(
                enabled=bool(settings.smart_limit_chase_enabled),
                max_attempts=chase_steps,
                interval_ms=chase_interval_ms,
                max_duration_seconds=chase_dur_s,
            )

            async def _submit_leg(
                idx: int,
                leg: dict[str, Any],
                target_list: list[dict[str, Any]],
            ) -> tuple[bool, int]:
                block_reason = await _assert_execution_still_valid()
                if block_reason is not None:
                    abort_state["reason"] = block_reason
                    return False, 0
                leg_sym = str(leg["trading_symbol"])
                leg_inst = await self.market_svc.get_instrument(db, leg_sym)
                leg_quote = await self.broker.get_quote(leg_inst.exchange, leg_inst.token, leg_inst.trading_symbol)
                leg_side = str(leg["side"]).upper()
                leg_px = (leg_quote.ask_price if leg_side == "BUY" else leg_quote.bid_price) or leg_quote.ltp
                leg_arrival_mid = compute_arrival_mid(leg_quote, fallback=leg_px)
                leg_qty = int(leg["quantity"])
                leg_idem = f"{server_idem_key}-leg-{idx}" if idx > 0 else server_idem_key
                leg_tag = f"{order_tag[:16]}L{idx}"[:20]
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
                    order_tag=leg_tag,
                    exchange=leg_inst.exchange,
                    trading_symbol=leg_inst.trading_symbol,
                    symbol_token=leg_inst.token,
                    side=leg_side,
                    order_type="LIMIT",
                    product_type=leg_product,
                    quantity=leg_qty,
                    limit_price=leg_px,
                    arrival_mid_price=leg_arrival_mid,
                    status="PENDING_SUBMIT",
                    order_purpose=_leg_purpose_exec,
                )
                db.add(leg_row)
                claim.status = "SUBMITTED"
                await db.commit()

                leg_req = BrokerOrderRequest(
                    exchange=leg_inst.exchange,
                    trading_symbol=leg_inst.trading_symbol,
                    symbol_token=leg_inst.token,
                    side=leg_side,
                    order_type="LIMIT",
                    product_type=leg_product,
                    duration="DAY",
                    quantity=leg_qty,
                    price=leg_px,
                    order_tag=leg_tag,
                    idempotency_key=leg_idem,
                )
                leg_chase_meta: dict[str, Any] = {}
                try:
                    res, leg_chase_meta = await execute_with_smart_limit_chase(
                        self.broker,
                        leg_req,
                        quote=leg_quote,
                        config=chase_cfg,
                    )
                    if leg_chase_meta.get("final_price"):
                        leg_row.limit_price = Decimal(str(leg_chase_meta["final_price"]))
                except (BrokerError, Exception) as exc:
                    recovered_id: str | None = None
                    with contextlib.suppress(Exception):
                        for item in await self.broker.get_order_book():
                            if item.order_tag == leg_tag:
                                recovered_id = item.broker_order_id
                                break
                    res = BrokerOrderResult(
                        accepted=recovered_id is not None,
                        uncertain=True,
                        broker_order_id=recovered_id,
                        status="UNCERTAIN",
                        message=str(exc),
                    )
                    leg_chase_meta = {"smart_chase_used": False, "error": str(exc), "steps": []}
                leg_row.broker_order_id = res.broker_order_id
                leg_row.raw_response = res.raw_response
                leg_row.status = (
                    "UNCERTAIN_RECONCILE"
                    if res.uncertain
                    else (res.status if res.accepted else "REJECTED")
                )
                if not res.accepted and not res.uncertain:
                    leg_row.rejection_reason = res.message
                for step_entry in leg_chase_meta.get("steps", []):
                    db.add(
                        BrokerOrderEvent(
                            broker_order_id_fk=leg_row.id,
                            event_type="SMART_ENTRY_STEP",
                            status=str(step_entry.get("status") or leg_row.status),
                            payload={**step_entry, "leg_index": idx},
                        )
                    )
                db.add(
                    BrokerOrderEvent(
                        broker_order_id_fk=leg_row.id,
                        event_type="SUBMIT_RESULT",
                        status=leg_row.status,
                        payload={
                            "broker_order_id": res.broker_order_id,
                            "message": res.message,
                            "leg_index": idx,
                            **leg_chase_meta,
                        },
                    )
                )
                await db.commit()

                filled_qty = 0
                if res.accepted and not res.uncertain:
                    polled_status, filled_qty, avg_px = await self._poll_order_fill(
                        res.broker_order_id, leg_qty, leg_row.status
                    )
                    leg_row.status = polled_status
                    leg_row.filled_quantity = filled_qty
                    if avg_px is not None:
                        leg_row.average_fill_price = avg_px
                    await db.commit()
                await publish_order_update(
                    user_id,
                    order_id=leg_row.id,
                    status=leg_row.status,
                    trading_symbol=leg_row.trading_symbol,
                    updated_at=leg_row.updated_at,
                )

                leg_ok = (
                    res.accepted
                    and not res.uncertain
                    and leg_row.status in _FILLED_STATUSES
                    and filled_qty >= leg_qty
                )
                rec = {"order_row": leg_row, "filled_qty": filled_qty}
                target_list.append(rec)
                leg_results.append(
                    {
                        "order_id": str(leg_row.id),
                        "trading_symbol": leg_inst.trading_symbol,
                        "side": leg_side,
                        "quantity": leg_qty,
                        "filled_quantity": filled_qty,
                        "status": leg_row.status,
                        "broker_order_id": res.broker_order_id,
                    }
                )
                return leg_ok, filled_qty

            # Phase A: Submit & poll ALL BUY hedge legs to confirmed fill before releasing any SELL leg
            for idx, leg in enumerate(buy_legs):
                leg_ok, _ = await _submit_leg(idx, leg, submitted_buy_records)
                if not leg_ok:
                    aborted = True
                    abort_reason = abort_state.get(
                        "reason", "BUY hedge leg failed or did not confirm full fill; SELL legs blocked."
                    )
                    cleanup_actions = await self._cancel_and_flatten_legs(
                        db,
                        user_id=user_id,
                        proposal=proposal,
                        approval_id=approval.id,
                        basket_id=basket_id,
                        submitted_legs=submitted_buy_records,
                        order_tag_base=order_tag,
                        server_idem_key=server_idem_key,
                    )
                    break

            # Phase B: Release SELL legs only after all BUY hedge legs filled completely
            if not aborted:
                for offset, leg in enumerate(sell_legs):
                    idx = len(buy_legs) + offset
                    leg_ok, _ = await _submit_leg(idx, leg, submitted_sell_records)
                    if not leg_ok:
                        aborted = True
                        abort_reason = abort_state.get(
                            "reason",
                            "SELL leg failed or timed out; cancelling resting legs and flattening filled legs.",
                        )
                        cleanup_actions = await self._cancel_and_flatten_legs(
                            db,
                            user_id=user_id,
                            proposal=proposal,
                            approval_id=approval.id,
                            basket_id=basket_id,
                            submitted_legs=[*submitted_buy_records, *submitted_sell_records],
                            order_tag_base=order_tag,
                            server_idem_key=server_idem_key,
                        )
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
                    message=abort_reason or "Basket leg failure; remaining legs blocked/flattened.",
                    dedup_key=f"live-abort-{proposal.id}",
                    payload={"proposal_id": str(proposal.id), "basket_id": str(basket_id)},
                )
                await trigger_safety_incident_live_lock(
                    db,
                    user_id=user_id,
                    incident_code="BASKET_PARTIAL_FLATTEN",
                    reason=abort_reason or "Partial basket failure forced emergency flatten",
                    details={"proposal_id": str(proposal.id), "basket_id": str(basket_id)},
                )
            await record_audit_log(
                db,
                action="LIVE_BASKET_SUBMITTED",
                resource_type="broker_order",
                actor_user_id=user_id,
                resource_id=str(basket_id),
                details={"aborted": aborted, "legs": leg_results, "cleanup": cleanup_actions},
            )
            await db.commit()
            for _cleanup in cleanup_actions:
                if _cleanup.get("order_id"):
                    await publish_order_update(
                        user_id,
                        order_id=_cleanup["order_id"],
                        status=str(_cleanup.get("status") or "PENDING_SUBMIT"),
                        trading_symbol=str(_cleanup.get("trading_symbol") or ""),
                    )
            return {
                "basket_id": str(basket_id),
                "is_multi_leg": True,
                "status": proposal.status,
                "aborted": aborted,
                "legs": leg_results,
                "cleanup_actions": cleanup_actions,
                "uncertain": any(item["status"] == "UNCERTAIN_RECONCILE" for item in leg_results),
            }

        block_reason = await _assert_execution_still_valid()
        if block_reason is not None:
            await self._invalidate_claimed_proposal(db, proposal=proposal, claim=claim)
            raise SafetyViolationError(block_reason, code="EXECUTION_REVALIDATION_FAILED")
        single_product = proposal.product_type or (
            "CARRYFORWARD" if proposal.holding_mode == "SWING" and inst.exchange in {"NFO", "BFO"} else "INTRADAY"
        )
        arrival_mid = compute_arrival_mid(quote, fallback=fresh_px)
        order_row = BrokerOrder(
            user_id=user_id,
            proposal_id=proposal.id,
            approval_id=approval.id,
            idempotency_key=server_idem_key,
            broker_name=self.broker.adapter_name,
            order_tag=order_tag,
            exchange=inst.exchange,
            trading_symbol=inst.trading_symbol,
            symbol_token=inst.token,
            side=proposal.side,
            order_type="LIMIT",
            product_type=single_product,
            quantity=proposal.quantity,
            limit_price=fresh_px,
            arrival_mid_price=arrival_mid,
            status="PENDING_SUBMIT",
            order_purpose=(
                "ADJUSTMENT"
                if (proposal.analysis_snapshot or {}).get("adjustment_rule")
                and (proposal.analysis_snapshot or {}).get("source_basket_id")
                else "ENTRY"
            ),
        )
        db.add(order_row)
        claim.status = "SUBMITTED"
        # C3: Commit PENDING_SUBMIT order row BEFORE any broker order submission
        await db.commit()

        order_req = BrokerOrderRequest(
            exchange=inst.exchange,
            trading_symbol=inst.trading_symbol,
            symbol_token=inst.token,
            side=proposal.side,
            order_type="LIMIT",
            product_type=single_product,
            duration="DAY",
            quantity=proposal.quantity,
            price=fresh_px,
            order_tag=order_tag,
            idempotency_key=server_idem_key,
        )
        chase_steps = max(1, min(3, int(settings.entry_chase_max_steps)))
        chase_dur_s = float(settings.entry_chase_max_duration_seconds)
        chase_interval_ms = 10 if settings.environment == "test" else int(
            (chase_dur_s / float(max(1, chase_steps - 1))) * 1000
        )
        try:
            res, chase_meta = await execute_with_smart_limit_chase(
                self.broker,
                order_req,
                quote=quote,
                config=SmartLimitChaseConfig(
                    enabled=bool(settings.smart_limit_chase_enabled),
                    max_attempts=chase_steps,
                    interval_ms=chase_interval_ms,
                    max_duration_seconds=chase_dur_s,
                ),
            )
            if chase_meta.get("final_price"):
                order_row.limit_price = Decimal(str(chase_meta["final_price"]))
        except (BrokerError, Exception) as exc:
            recovered_id = None
            with contextlib.suppress(Exception):
                for item in await self.broker.get_order_book():
                    if item.order_tag == order_tag:
                        recovered_id = item.broker_order_id
                        break
            res = BrokerOrderResult(
                accepted=recovered_id is not None,
                uncertain=True,
                broker_order_id=recovered_id,
                status="UNCERTAIN",
                message=str(exc),
            )
            chase_meta = {"smart_chase_used": False, "error": str(exc), "steps": []}

        order_row.broker_order_id = res.broker_order_id
        order_row.raw_response = res.raw_response
        if res.uncertain:
            order_row.status = "UNCERTAIN_RECONCILE"
            proposal.status = "EXECUTING"
        elif res.accepted:
            # M-01: acceptance is not execution. Poll for the fill;
            # EXECUTED only on confirmed fill, otherwise leave the
            # proposal EXECUTING for the reconciler.
            polled_status, filled_qty, avg_px = await self._poll_order_fill(
                res.broker_order_id, proposal.quantity, res.status
            )
            order_row.status = polled_status
            order_row.filled_quantity = filled_qty
            if avg_px is not None:
                order_row.average_fill_price = avg_px
            if polled_status in _FILLED_STATUSES and filled_qty >= proposal.quantity:
                proposal.status = "EXECUTED"
            elif polled_status in _TERMINAL_FAILURE_STATUSES:
                order_row.rejection_reason = res.message
                proposal.status = "PARTIAL_ABORTED" if filled_qty > 0 else "REJECTED"
            else:
                proposal.status = "EXECUTING"
        else:
            order_row.status = "REJECTED"
            order_row.rejection_reason = res.message
            proposal.status = "REJECTED"

        for step_entry in chase_meta.get("steps", []):
            db.add(
                BrokerOrderEvent(
                    broker_order_id_fk=order_row.id,
                    event_type="SMART_ENTRY_STEP",
                    status=str(step_entry.get("status") or order_row.status),
                    payload=step_entry,
                )
            )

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
        await publish_order_update(
            user_id,
            order_id=order_row.id,
            status=order_row.status,
            trading_symbol=order_row.trading_symbol,
            updated_at=order_row.updated_at,
        )
        return {
            "order_id": str(order_row.id),
            "broker_order_id": order_row.broker_order_id,
            "status": order_row.status,
            "uncertain": res.uncertain,
            "message": res.message,
            "smart_chase": chase_meta,
        }
