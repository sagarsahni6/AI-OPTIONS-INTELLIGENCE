from __future__ import annotations

import asyncio
import contextlib
import uuid
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter, BrokerOrderRequest, BrokerOrderResult, normalize_broker_order_status
from app.core.config import get_settings
from app.core.exceptions import BrokerError, ConflictError
from app.core.locks import acquire_position_lock
from app.execution.smart_executor import (
    MarketableLimitExitConfig,
    compute_arrival_mid,
    execute_marketable_limit_exit,
    resolve_protection_band_pct,
)
from app.models.market import Instrument
from app.models.trading import BrokerOrder, BrokerOrderEvent, Position, PositionEvent, TradeApproval
from app.websocket.hub import publish_order_update, publish_ws_event


async def submit_live_position_exit(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    pos: Position,
    user_id: uuid.UUID,
    actor_user_id: uuid.UUID | None = None,
    reason: str = "MANUAL_EXIT",
    step_interval_seconds: float | None = None,
) -> dict[str, Any]:
    """Acquire lock, CAS OPEN->EXIT_PENDING, commit PENDING_SUBMIT, and exit via marketable LIMIT."""
    async with acquire_position_lock(user_id, pos.id, ttl_seconds=95) as acquired:
        if not acquired:
            raise ConflictError(
                f"Position '{pos.id}' exit already in progress",
                code="EXIT_LOCK_CONTENTION",
            )

        cas_res = await db.execute(
            update(Position)
            .where(
                Position.id == pos.id,
                Position.user_id == user_id,
                Position.status.in_(["OPEN", "EXIT_REJECTED"]),
            )
            .values(status="EXIT_PENDING", exit_reason=reason)
        )
        if cast("CursorResult[Any]", cas_res).rowcount != 1:
            await db.rollback()
            raise ConflictError(f"Position is already '{pos.status}'", code="POSITION_NOT_OPEN")
        prior_status = pos.status if pos.status in {"OPEN", "EXIT_REJECTED"} else "OPEN"

        async def _restore_position_status() -> None:
            await db.execute(
                update(Position)
                .where(Position.id == pos.id, Position.user_id == user_id)
                .values(status=prior_status)
            )
            await db.commit()
            pos.status = prior_status

        settings = get_settings()
        exchange = pos.exchange or "NFO"
        inst = await db.scalar(select(Instrument).where(Instrument.token == pos.symbol_token))
        if exchange == "NFO" and inst is not None and inst.exchange:
            exchange = inst.exchange

        # Fetch the exit quote BEFORE touching the resting broker SL
        # (H-03): a quote failure must not strip broker protection.
        try:
            quote = await broker.get_quote(exchange, pos.symbol_token, pos.trading_symbol)
        except Exception as exc:  # noqa: BLE001
            await _restore_position_status()
            raise BrokerError(f"Exit quote unavailable for {pos.trading_symbol}: {exc}") from exc
        exit_side = "SELL" if pos.side.upper() == "BUY" else "BUY"
        exit_px = (quote.bid_price if exit_side == "SELL" else quote.ask_price) or quote.ltp
        if exit_px <= Decimal("0"):
            await _restore_position_status()
            raise BrokerError(f"Exit quote non-positive for {pos.trading_symbol}; exit not submitted")

        # Cancel the resting broker SL and CONFIRM it is terminal before
        # submitting the active exit (H-03): an unconfirmed cancel lets
        # SL trigger + exit both fill (double close / reverse position).
        if pos.sl_broker_order_id:
            sl_broker_id = pos.sl_broker_order_id
            with contextlib.suppress(Exception):
                await broker.cancel_order(sl_broker_id, variety="STOPLOSS")
            sl_terminal: str | None = None
            sl_filled = 0
            for _attempt in range(6):
                try:
                    sl_status = await broker.get_order_status(sl_broker_id)
                except Exception:  # noqa: BLE001
                    sl_status = None
                if sl_status is not None:
                    norm = normalize_broker_order_status(
                        sl_status.status,
                        filled_quantity=sl_status.filled_quantity,
                        quantity=sl_status.quantity,
                    )
                    sl_filled = sl_status.filled_quantity
                    if norm in {"CANCELLED", "REJECTED", "COMPLETE"} or sl_filled > 0:
                        sl_terminal = norm
                        break
                await asyncio.sleep(0.2)
            sl_order = await db.scalar(
                select(BrokerOrder).where(BrokerOrder.broker_order_id == sl_broker_id)
            )
            if sl_terminal == "COMPLETE" or sl_filled > 0:
                # The SL filled during the cancel: the position is
                # closing via the SL; do NOT submit a second exit.
                if sl_order is not None:
                    sl_order.status = "COMPLETE"
                pos.status = "EXIT_PENDING"
                await db.commit()
                return {
                    "position_id": str(pos.id),
                    "order_id": str(sl_order.id) if sl_order is not None else None,
                    "status": "EXIT_PENDING",
                    "order_type": "LIMIT",
                    "broker_order_id": sl_broker_id,
                    "broker_accepted": True,
                    "uncertain": False,
                    "message": "Broker SL filled during cancel; exit aborted, reconciliation will close position",
                    "reason": reason,
                    "marketable_limit": {},
                }
            if sl_terminal is None:
                if sl_order is not None:
                    sl_order.status = "CANCEL_REQUESTED"
                await _restore_position_status()
                raise ConflictError(
                    "Broker SL cancel not confirmed terminal; exit deferred to avoid double-close",
                    code="SL_CANCEL_UNCONFIRMED",
                )
            if sl_order is not None:
                sl_order.status = sl_terminal
            pos.sl_broker_order_id = None

        arrival_mid = compute_arrival_mid(quote, fallback=exit_px)
        band_pct = resolve_protection_band_pct(
            instrument_type=inst.instrument_type if inst else None,
            exchange=exchange,
            underlying_name=inst.underlying_name if inst else None,
        )

        prior_exits = int(
            (
                await db.scalar(
                    select(func.count(BrokerOrder.id)).where(
                        BrokerOrder.user_id == user_id,
                        BrokerOrder.idempotency_key.like(f"exit-{pos.id}%"),
                    )
                )
            )
            or 0
        )
        idem_key = f"exit-{pos.id}" if prior_exits == 0 else f"exit-{pos.id}-{prior_exits}"
        tag_prefix = settings.angel_order_tag_prefix[:4]
        order_tag = f"{tag_prefix}X{str(pos.id).replace('-', '')[:10]}R{prior_exits}"[:20]

        approval_id: uuid.UUID | None = None
        if pos.proposal_id is not None:
            approval_id = await db.scalar(select(TradeApproval.id).where(TradeApproval.proposal_id == pos.proposal_id))

        product_type = pos.product_type or (
            "CARRYFORWARD" if pos.holding_mode == "SWING" and exchange in {"NFO", "BFO"} else "INTRADAY"
        )
        exit_order = BrokerOrder(
            user_id=user_id,
            proposal_id=pos.proposal_id,
            approval_id=approval_id,
            basket_id=pos.basket_id,
            idempotency_key=idem_key,
            broker_name=broker.adapter_name,
            order_tag=order_tag,
            exchange=exchange,
            trading_symbol=pos.trading_symbol,
            symbol_token=pos.symbol_token,
            side=exit_side,
            order_type="LIMIT",
            product_type=product_type,
            quantity=pos.quantity,
            limit_price=exit_px,
            arrival_mid_price=arrival_mid,
            status="PENDING_SUBMIT",
            order_purpose="EXIT",
        )
        db.add(exit_order)
        # C3: Commit PENDING_SUBMIT exit order + EXIT_PENDING CAS before calling broker
        await db.commit()
        await db.refresh(pos)

        interval_override = step_interval_seconds
        if interval_override is None and settings.environment == "test":
            interval_override = 0.01

        exit_cfg = MarketableLimitExitConfig(
            band_pct=band_pct,
            max_steps=min(3, max(1, int(settings.marketable_limit_max_steps))),
            max_duration_seconds=min(90.0, float(settings.marketable_limit_max_duration_seconds)),
            step_interval_seconds=interval_override,
        )
        req = BrokerOrderRequest(
            exchange=exchange,
            trading_symbol=pos.trading_symbol,
            symbol_token=pos.symbol_token,
            side=exit_side,
            order_type="LIMIT",
            product_type=product_type,
            duration="DAY",
            quantity=pos.quantity,
            price=exit_px,
            order_tag=order_tag,
            idempotency_key=idem_key,
        )

        exit_meta: dict[str, Any] = {}
        try:
            res, exit_meta = await execute_marketable_limit_exit(
                broker,
                req,
                quote=quote,
                config=exit_cfg,
            )
            if exit_meta.get("final_price"):
                exit_order.limit_price = Decimal(str(exit_meta["final_price"]))
        except (BrokerError, Exception) as exc:
            # Recover the broker order id by tag before declaring the
            # outcome id-less (H-14): the exit order may be resting.
            recovered_id: str | None = None
            with contextlib.suppress(Exception):
                for item in await broker.get_order_book():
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
            exit_meta = {"engine": "MARKETABLE_LIMIT_EXIT", "error": str(exc), "steps": []}

        exit_order.broker_order_id = res.broker_order_id
        exit_order.raw_response = res.raw_response
        pos.exit_reason = reason
        if res.uncertain:
            exit_order.status = "UNCERTAIN_RECONCILE"
            pos.status = "UNCERTAIN_RECONCILE"
        elif res.accepted:
            # Leave awaiting reconciliation until reconciler records the Execution row & closes Position
            exit_order.status = "SUBMITTED"
            pos.status = "EXIT_PENDING"
        else:
            exit_order.status = "REJECTED"
            exit_order.rejection_reason = res.message
            pos.status = "EXIT_REJECTED"

        for step_entry in exit_meta.get("steps", []):
            db.add(
                BrokerOrderEvent(
                    broker_order_id_fk=exit_order.id,
                    event_type="MARKETABLE_LIMIT_STEP",
                    status=str(step_entry.get("status") or exit_order.status),
                    payload=step_entry,
                )
            )

        db.add(
            BrokerOrderEvent(
                broker_order_id_fk=exit_order.id,
                event_type="EXIT_SUBMIT_RESULT",
                status=exit_order.status,
                payload={
                    "broker_order_id": res.broker_order_id,
                    "reason": reason,
                    "message": res.message,
                    **exit_meta,
                },
            )
        )
        db.add(
            PositionEvent(
                position_id=pos.id,
                event_type="EXIT_ORDER_SUBMITTED",
                price=exit_order.limit_price or exit_px,
                pnl_inr=pos.unrealized_pnl_inr,
                notes=(
                    f"reason={reason}, order_type=LIMIT, broker_order_id={res.broker_order_id}, "
                    f"status={pos.status}, steps={exit_meta.get('steps_executed', 1)}, msg={res.message}"
                ),
            )
        )
        await record_audit_log(
            db,
            action="LIVE_POSITION_EXIT_SUBMITTED",
            resource_type="position",
            actor_user_id=actor_user_id or user_id,
            resource_id=str(pos.id),
            details={
                "order_id": str(exit_order.id),
                "trading_symbol": pos.trading_symbol,
                "exit_side": exit_side,
                "order_type": "LIMIT",
                "quantity": pos.quantity,
                "broker_order_id": res.broker_order_id,
                "status": pos.status,
                "uncertain": res.uncertain,
                "reason": reason,
                "marketable_limit": exit_meta,
            },
        )
        await db.commit()
        await publish_order_update(
            user_id,
            order_id=exit_order.id,
            status=exit_order.status,
            trading_symbol=exit_order.trading_symbol,
            updated_at=exit_order.updated_at,
        )
        await publish_ws_event(
            f"user:{user_id}:positions",
            "POSITION_EXIT_SUBMITTED",
            {
                "position_id": str(pos.id),
                "order_id": str(exit_order.id),
                "trading_symbol": pos.trading_symbol,
                "order_type": "LIMIT",
                "status": pos.status,
                "reason": reason,
            },
        )
        return {
            "position_id": str(pos.id),
            "order_id": str(exit_order.id),
            "status": pos.status,
            "order_type": "LIMIT",
            "broker_order_id": res.broker_order_id,
            "broker_accepted": res.accepted,
            "uncertain": res.uncertain,
            "message": res.message,
            "reason": reason,
            "marketable_limit": exit_meta,
        }
