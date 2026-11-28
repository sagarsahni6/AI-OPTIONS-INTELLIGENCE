from __future__ import annotations

import uuid
from datetime import time
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.backtesting.charges import calculate_option_trade_charges
from app.brokers.base import BrokerAdapter
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, SafetyViolationError
from app.core.time_utils import IST, to_ist, utc_now
from app.journal.service import record_journal_entry
from app.market_data.ingestion.service import MarketDataService
from app.market_data.quality.validator import validate_quote_quality
from app.models.market import Instrument
from app.models.paper import (
    PaperAccount,
    PaperExecution,
    PaperOrder,
    PaperPosition,
    PaperPositionEvent,
)
from app.models.risk import DailyRiskSnapshot, RiskProfile
from app.monitoring.metrics import order_submissions_total
from app.notifications.service import NotificationService, NotificationType
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import get_or_create_risk_profile


class PaperTradingEngine:
    """Strictly isolated event-driven paper trading engine using configured market quotes.

    Never writes to live broker_orders/executions/positions tables.
    """

    def __init__(self, broker: BrokerAdapter, slippage_bps: Decimal = Decimal("10.0")) -> None:
        self.broker = broker
        self.market_svc = MarketDataService(broker)
        self.slippage_bps = slippage_bps
        self.notifier = NotificationService()

    async def get_or_create_account(self, db: AsyncSession, user_id: uuid.UUID) -> PaperAccount:
        acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
        if acc is None:
            settings = get_settings()
            acc = PaperAccount(
                user_id=user_id,
                initial_capital_inr=settings.initial_capital_inr,
                cash_balance_inr=settings.initial_capital_inr,
                reserved_margin_inr=Decimal("0.00"),
                realized_pnl_inr=Decimal("0.00"),
                total_charges_inr=Decimal("0.00"),
            )
            db.add(acc)
            await db.flush()
        return acc

    async def _update_daily_risk_after_close(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        profile: RiskProfile,
        realized_delta: Decimal,
    ) -> None:
        today_ist = utc_now().astimezone(IST).date()
        snap = await db.scalar(
            select(DailyRiskSnapshot).where(
                DailyRiskSnapshot.user_id == user_id,
                DailyRiskSnapshot.trading_date == today_ist,
                DailyRiskSnapshot.execution_mode == "PAPER",
            )
        )
        if snap is None:
            snap = DailyRiskSnapshot(
                user_id=user_id,
                trading_date=today_ist,
                execution_mode="PAPER",
                realized_pnl_inr=Decimal("0.00"),
                unrealized_pnl_inr=Decimal("0.00"),
                consecutive_losses=0,
            )
            db.add(snap)

        snap.realized_pnl_inr = (snap.realized_pnl_inr + realized_delta).quantize(Decimal("0.01"))
        if realized_delta < Decimal("0.00"):
            snap.consecutive_losses += 1
        elif realized_delta > Decimal("0.00"):
            snap.consecutive_losses = 0

        daily_limit = (profile.capital_inr * profile.daily_loss_limit_pct / Decimal("100")).quantize(Decimal("0.01"))
        if snap.realized_pnl_inr <= -daily_limit:
            snap.daily_lockout_triggered = True
            await self.notifier.emit(
                db,
                user_id=user_id,
                event_type=NotificationType.DAILY_RISK_LOCKOUT,
                severity="CRITICAL",
                title="Daily Loss Limit Reached (Paper)",
                message=f"Paper realized P&L {snap.realized_pnl_inr} breached -{daily_limit}.",
                dedup_key=f"paper-daily-lockout-{today_ist.isoformat()}",
            )

    async def submit_order(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        trading_symbol: str,
        side: str,
        order_type: str,
        lots: int = 1,
        limit_price: Decimal | None = None,
        stop_loss_price: Decimal | None = None,
        target_price: Decimal | None = None,
        strategy_code: str = "MANUAL_PAPER",
    ) -> dict[str, Any]:
        settings = get_settings()
        acc = await self.get_or_create_account(db, user_id)
        profile = await get_or_create_risk_profile(db, user_id)
        inst: Instrument = await self.market_svc.get_instrument(db, trading_symbol)

        quote = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
        qual = validate_quote_quality(quote, max_stale_ms=settings.market_data_stale_ms)
        if not qual.is_valid:
            order_submissions_total.labels("PAPER", "REJECTED_STALE").inc()
            raise SafetyViolationError(
                f"Market data invalid/stale for {inst.trading_symbol}: {', '.join(qual.warnings)}",
                code="MARKET_DATA_INVALID",
            )

        open_positions = (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()

        entry_px = limit_price if (order_type == "LIMIT" and limit_price) else (quote.ask_price or quote.ltp)
        sl_px = stop_loss_price or (entry_px * Decimal("0.97")).quantize(Decimal("0.05"))
        tgt_px = target_price or (entry_px * Decimal("1.10")).quantize(Decimal("0.05"))

        today_ist = utc_now().astimezone(IST).date()
        daily_snap = await db.scalar(
            select(DailyRiskSnapshot).where(
                DailyRiskSnapshot.user_id == user_id,
                DailyRiskSnapshot.trading_date == today_ist,
                DailyRiskSnapshot.execution_mode == "PAPER",
            )
        )

        # Deterministic pre-trade risk check
        risk_out = DeterministicRiskEngine().evaluate(
            profile,
            RiskEvaluationInput(
                user_id=user_id,
                execution_mode="PAPER",
                underlying_name=inst.underlying_name,
                trading_symbol=inst.trading_symbol,
                instrument_active=inst.is_active,
                is_eligible_fno=inst.is_eligible_fno,
                expiry_date=inst.expiry_date or today_ist,
                lot_size=inst.lot_size,
                freeze_quantity=inst.freeze_quantity,
                side=side.upper(),
                is_defined_risk=(side.upper() == "BUY"),
                is_multi_leg=False,
                entry_price=entry_px,
                stop_loss_price=sl_px,
                target_price=tgt_px,
                bid_price=quote.bid_price,
                ask_price=quote.ask_price,
                live_ltp=quote.ltp,
                quote_ts_utc=quote.quote_ts_utc,
                quote_provenance="PAPER",
                available_funds_inr=acc.cash_balance_inr - acc.reserved_margin_inr,
                required_margin_per_lot_inr=(entry_px * Decimal(inst.lot_size)).quantize(Decimal("0.01")),
                margin_is_estimated=True,
                estimated_charges_per_lot_inr=Decimal("25.00"),
                today_realized_pnl_inr=daily_snap.realized_pnl_inr if daily_snap else Decimal("0.00"),
                open_positions_count=len(open_positions),
                open_exposure_inr=acc.reserved_margin_inr,
                open_symbols=[p.trading_symbol for p in open_positions],
                consecutive_losses=daily_snap.consecutive_losses if daily_snap else 0,
                daily_lockout=bool(daily_snap.daily_lockout_triggered) if daily_snap else False,
            ),
        )
        if not risk_out.passed:
            order_submissions_total.labels("PAPER", "REJECTED_RISK").inc()
            await self.notifier.emit(
                db,
                user_id=user_id,
                event_type=NotificationType.ORDER_REJECTED,
                severity="WARNING",
                title="Paper Order Rejected by Risk Engine",
                message=f"{inst.trading_symbol}: {', '.join(risk_out.failed_rules)}",
                dedup_key=f"paper-reject-{inst.trading_symbol}-{utc_now().strftime('%Y%m%d%H%M%S')}",
            )
            await db.commit()
            raise SafetyViolationError(
                f"Risk check failed: {', '.join(risk_out.failed_rules)}",
                code="RISK_REJECTED",
                details={"failed_rules": risk_out.failed_rules, "checks": risk_out.check_results},
            )

        requested_qty = min(lots * inst.lot_size, risk_out.computed_quantity)
        order = PaperOrder(
            paper_account_id=acc.id,
            trading_symbol=inst.trading_symbol,
            symbol_token=inst.token,
            expiry_date=inst.expiry_date,
            side=side.upper(),
            order_type=order_type.upper(),
            quantity=requested_qty,
            filled_quantity=0,
            limit_price=limit_price,
            stop_loss_price=sl_px,
            target_price=tgt_px,
            status="OPEN",
            metadata_payload={"strategy_code": strategy_code, "lot_size": inst.lot_size},
        )
        db.add(order)
        await db.flush()

        # Check immediate execution eligibility
        ask_px = quote.ask_price or quote.ltp
        bid_px = quote.bid_price or quote.ltp
        can_fill_now = (
            order_type.upper() == "MARKET"
            or (side.upper() == "BUY" and limit_price is not None and ask_px <= limit_price)
            or (side.upper() == "SELL" and limit_price is not None and bid_px >= limit_price)
        )

        if can_fill_now:
            avail_depth = (quote.ask_qty if side.upper() == "BUY" else quote.bid_qty) or requested_qty
            fill_qty = min(requested_qty, max(inst.lot_size, (avail_depth // inst.lot_size) * inst.lot_size))
            base_px = ask_px if side.upper() == "BUY" else bid_px
            slip_pts = (base_px * (self.slippage_bps / Decimal("10000"))).quantize(Decimal("0.05"))
            fill_px = (base_px + slip_pts) if side.upper() == "BUY" else max(Decimal("0.05"), base_px - slip_pts)
            charges = calculate_option_trade_charges(side=side, price=fill_px, quantity=fill_qty).total_charges_inr

            order.filled_quantity = fill_qty
            order.average_fill_price = fill_px
            order.status = "FILLED" if fill_qty == requested_qty else "PARTIAL"

            db.add(
                PaperExecution(
                    paper_order_id=order.id,
                    trading_symbol=inst.trading_symbol,
                    side=side.upper(),
                    quantity=fill_qty,
                    fill_price=fill_px,
                    slippage_points=slip_pts,
                    charges_inr=charges,
                    executed_at=utc_now(),
                )
            )

            notional = (fill_px * Decimal(fill_qty)).quantize(Decimal("0.01"))
            acc.cash_balance_inr = (acc.cash_balance_inr - charges).quantize(Decimal("0.01"))
            acc.reserved_margin_inr = (acc.reserved_margin_inr + notional).quantize(Decimal("0.01"))
            acc.total_charges_inr = (acc.total_charges_inr + charges).quantize(Decimal("0.01"))

            pos = PaperPosition(
                paper_account_id=acc.id,
                trading_symbol=inst.trading_symbol,
                symbol_token=inst.token,
                expiry_date=inst.expiry_date,
                side=side.upper(),
                quantity=fill_qty,
                lot_size=inst.lot_size,
                average_entry_price=fill_px,
                current_price=fill_px,
                stop_loss_price=sl_px,
                target_price=tgt_px,
                realized_pnl_inr=Decimal("0.00"),
                unrealized_pnl_inr=Decimal("0.00"),
                status="OPEN",
            )
            db.add(pos)
            await db.flush()
            db.add(
                PaperPositionEvent(
                    paper_position_id=pos.id,
                    event_type="OPENED",
                    trigger_price=fill_px,
                    pnl_inr=Decimal("0.00"),
                    details=f"Filled {fill_qty} qty @ {fill_px} (charges ₹{charges})",
                )
            )
            order_submissions_total.labels("PAPER", order.status).inc()
            await self.notifier.emit(
                db,
                user_id=user_id,
                event_type=(
                    NotificationType.ORDER_PARTIALLY_FILLED
                    if order.status == "PARTIAL"
                    else NotificationType.ORDER_ACCEPTED
                ),
                title=f"Paper Order {order.status}",
                message=f"{side.upper()} {fill_qty} {inst.trading_symbol} @ ₹{fill_px}",
                dedup_key=f"paper-order-{order.id}",
            )
        else:
            order_submissions_total.labels("PAPER", "OPEN").inc()

        await record_audit_log(
            db,
            action="PAPER_ORDER_SUBMITTED",
            resource_type="paper_order",
            actor_user_id=user_id,
            resource_id=str(order.id),
            details={"symbol": inst.trading_symbol, "status": order.status, "qty": requested_qty},
        )
        await db.commit()
        return {
            "order_id": str(order.id),
            "trading_symbol": order.trading_symbol,
            "status": order.status,
            "requested_quantity": order.quantity,
            "filled_quantity": order.filled_quantity,
            "average_fill_price": str(order.average_fill_price) if order.average_fill_price else None,
            "provenance": "PAPER",
        }

    async def exit_position(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        position_id: uuid.UUID,
        exit_price_override: Decimal | None = None,
        exit_reason: str = "MANUAL_EXIT",
    ) -> dict[str, Any]:
        acc = await self.get_or_create_account(db, user_id)
        profile = await get_or_create_risk_profile(db, user_id)
        pos = await db.scalar(
            select(PaperPosition).where(
                PaperPosition.id == position_id,
                PaperPosition.paper_account_id == acc.id,
            )
        )
        if pos is None:
            raise NotFoundError("PaperPosition", str(position_id))
        if pos.status != "OPEN":
            raise SafetyViolationError("Paper position is already closed", code="POSITION_CLOSED")

        if exit_price_override is not None:
            exit_px = exit_price_override
        else:
            quote = await self.broker.get_quote("NFO", pos.symbol_token, pos.trading_symbol)
            base_px = (quote.bid_price or quote.ltp) if pos.side == "BUY" else (quote.ask_price or quote.ltp)
            slip_pts = (base_px * (self.slippage_bps / Decimal("10000"))).quantize(Decimal("0.05"))
            exit_px = max(Decimal("0.05"), base_px - slip_pts)

        exit_charges = calculate_option_trade_charges(
            side="SELL" if pos.side == "BUY" else "BUY",
            price=exit_px,
            quantity=pos.quantity,
        ).total_charges_inr

        gross_pnl = (
            (exit_px - pos.average_entry_price) * Decimal(pos.quantity)
            if pos.side == "BUY"
            else (pos.average_entry_price - exit_px) * Decimal(pos.quantity)
        )
        net_pnl = (gross_pnl - exit_charges).quantize(Decimal("0.01"))

        entry_notional = (pos.average_entry_price * Decimal(pos.quantity)).quantize(Decimal("0.01"))
        acc.reserved_margin_inr = max(Decimal("0.00"), acc.reserved_margin_inr - entry_notional)
        acc.cash_balance_inr = (acc.cash_balance_inr + net_pnl).quantize(Decimal("0.01"))
        acc.realized_pnl_inr = (acc.realized_pnl_inr + net_pnl).quantize(Decimal("0.01"))
        acc.total_charges_inr = (acc.total_charges_inr + exit_charges).quantize(Decimal("0.01"))

        pos.current_price = exit_px
        pos.realized_pnl_inr = net_pnl
        pos.unrealized_pnl_inr = Decimal("0.00")
        pos.status = "CLOSED"
        pos.closed_at = utc_now()

        db.add(
            PaperPositionEvent(
                paper_position_id=pos.id,
                event_type=exit_reason,
                trigger_price=exit_px,
                pnl_inr=net_pnl,
                details=f"Closed {pos.quantity} qty @ ₹{exit_px} ({exit_reason})",
            )
        )

        outcome = "WIN" if net_pnl > Decimal("0") else ("LOSS" if net_pnl < Decimal("0") else "BREAKEVEN")
        await record_journal_entry(
            db,
            user_id=user_id,
            execution_mode="PAPER",
            underlying_name=pos.trading_symbol[:5],
            trading_symbol=pos.trading_symbol,
            strategy_code="PAPER_EXECUTION",
            market_regime="PAPER_SESSION",
            outcome_status=outcome,
            net_pnl_inr=net_pnl,
            charges_inr=exit_charges,
            entry_ts=pos.opened_at,
            exit_ts=pos.closed_at,
            notes=exit_reason,
        )
        await self._update_daily_risk_after_close(db, user_id=user_id, profile=profile, realized_delta=net_pnl)
        await db.commit()
        return {
            "position_id": str(pos.id),
            "status": pos.status,
            "exit_price": str(exit_px),
            "net_pnl_inr": str(net_pnl),
            "exit_reason": exit_reason,
        }

    async def monitor_open_positions(self, db: AsyncSession, *, user_id: uuid.UUID) -> list[dict[str, Any]]:
        acc = await self.get_or_create_account(db, user_id)
        positions = (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
        now = utc_now()
        now_ist = to_ist(now)
        actions: list[dict[str, Any]] = []

        for pos in positions:
            quote = await self.broker.get_quote("NFO", pos.symbol_token, pos.trading_symbol)
            ltp = quote.ltp
            pos.current_price = ltp
            pos.unrealized_pnl_inr = ((ltp - pos.average_entry_price) * Decimal(pos.quantity)).quantize(Decimal("0.01"))
            reason: str | None = None
            if pos.stop_loss_price and ltp <= pos.stop_loss_price:
                reason = "STOP_LOSS_TRIGGERED"
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.STOP_LOSS_TRIGGERED,
                    severity="WARNING",
                    title="Paper Stop-Loss Triggered",
                    message=f"{pos.trading_symbol} hit SL @ ₹{ltp}",
                    dedup_key=f"sl-{pos.id}",
                )
            elif pos.target_price and ltp >= pos.target_price:
                reason = "TARGET_REACHED"
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.TARGET_REACHED,
                    title="Paper Target Reached",
                    message=f"{pos.trading_symbol} hit target @ ₹{ltp}",
                    dedup_key=f"tgt-{pos.id}",
                )
            elif pos.expiry_date and pos.expiry_date < now_ist.date():
                reason = "EXPIRY_SETTLEMENT"
            elif now_ist.time() >= time(15, 25):
                reason = "SESSION_EOD_SQUAREOFF"

            if reason:
                closed = await self.exit_position(db, user_id=user_id, position_id=pos.id, exit_reason=reason)
                actions.append(closed)
        await db.commit()
        return actions

    async def reset_account(self, db: AsyncSession, *, user_id: uuid.UUID) -> dict[str, Any]:
        settings = get_settings()
        acc = await self.get_or_create_account(db, user_id)
        open_pos = (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
        for p in open_pos:
            p.status = "CLOSED"
            p.closed_at = utc_now()
        open_orders = (
            await db.scalars(
                select(PaperOrder)
                .where(
                    PaperOrder.paper_account_id == acc.id,
                    PaperOrder.status.in_(["OPEN", "PARTIAL"]),
                )
                .order_by(desc(PaperOrder.created_at))
            )
        ).all()
        for o in open_orders:
            o.status = "CANCELLED"

        acc.initial_capital_inr = settings.initial_capital_inr
        acc.cash_balance_inr = settings.initial_capital_inr
        acc.reserved_margin_inr = Decimal("0.00")
        acc.realized_pnl_inr = Decimal("0.00")
        acc.total_charges_inr = Decimal("0.00")
        await record_audit_log(
            db,
            action="PAPER_ACCOUNT_RESET",
            resource_type="paper_account",
            actor_user_id=user_id,
            resource_id=str(acc.id),
        )
        await db.commit()
        return {"status": "reset", "cash_balance_inr": str(acc.cash_balance_inr)}
