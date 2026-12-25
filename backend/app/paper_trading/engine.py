from __future__ import annotations

import contextlib
import math
import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import desc, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.audit.service import record_audit_log
from app.backtesting.charges import calculate_option_trade_charges
from app.brokers.base import BrokerAdapter, BrokerQuote, MarginLegRequest
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, SafetyViolationError
from app.core.locks import acquire_position_lock
from app.core.time_utils import (
    IST,
    NSE_EXPIRY_POSITION_FLATTEN,
    NSE_INTRADAY_SQUAREOFF,
    to_ist,
    utc_now,
)
from app.journal.service import record_journal_entry
from app.market_data.ingestion.service import MarketDataService
from app.market_data.quality.scoring import compute_symbol_data_quality
from app.market_data.quality.validator import validate_quote_quality
from app.models.ai import AIAnalysis
from app.models.analytics import RegimeSnapshot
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
from app.risk.exit_discipline import (
    compute_basket_net_credit_inr,
    evaluate_0dte_flatten_due,
    evaluate_monthly_roll_exit,
    evaluate_premium_exit_discipline,
)
from app.risk.kill_switch import count_open_baskets, get_or_create_risk_profile, record_daily_realized_pnl
from app.risk.portfolio_guard import get_correlation_matrix_safe
from app.risk.profit_gates import (
    apply_due_risk_limit_updates,
    classify_strategy_sleeve,
    compute_drawdown_ladder_state,
    is_short_vol_strategy,
)
from app.risk.state import compute_live_risk_state, compute_stress_loss_per_lot
from app.websocket.hub import publish_ws_event


def round_to_tick(price: Decimal, tick: Decimal = Decimal("0.05")) -> Decimal:
    """Round price to exact tick increments (e.g. 0.05 INR for NSE options)."""
    return ((price / tick).quantize(Decimal("1")) * tick).quantize(Decimal("0.01"))


def simulate_broker_sl_fill(
    *,
    side: str,
    stop_price: Decimal,
    bid_price: Decimal | None,
    ask_price: Decimal | None,
    ltp: Decimal,
    slippage_bps: Decimal = Decimal("10.0"),
) -> Decimal:
    """Simulate a broker-side SL-M fill for paper parity with live gap risk.

    A resting SL-M fills at the first available executable price after the
    trigger, not at the stop: when the market gaps through the stop the fill
    is the gapped bid/ask (worse than the stop), plus slippage.
    """
    is_buy = side.upper() == "BUY"
    if is_buy:
        executable = bid_price if (bid_price is not None and bid_price > Decimal("0")) else ltp
        base = min(stop_price, executable)
        slip = round_to_tick(base * (slippage_bps / Decimal("10000")))
        return max(Decimal("0.05"), base - slip)
    executable = ask_price if (ask_price is not None and ask_price > Decimal("0")) else ltp
    base = max(stop_price, executable)
    slip = round_to_tick(base * (slippage_bps / Decimal("10000")))
    return base + slip


async def _resolve_latest_regime(db: AsyncSession, underlying: str) -> str:
    reg_row = await db.scalar(
        select(RegimeSnapshot)
        .join(Instrument, RegimeSnapshot.instrument_id == Instrument.id)
        .where(Instrument.underlying_name == underlying.upper())
        .order_by(desc(RegimeSnapshot.snapshot_ts))
        .limit(1)
    )
    if reg_row is not None and reg_row.regime and reg_row.regime != "INSUFFICIENT_DATA":
        return str(reg_row.regime)
    ai_row = await db.scalar(
        select(AIAnalysis)
        .where(AIAnalysis.instrument == underlying.upper())
        .order_by(desc(AIAnalysis.created_at))
        .limit(1)
    )
    if ai_row is not None and ai_row.market_regime and ai_row.market_regime != "INSUFFICIENT_DATA":
        return str(ai_row.market_regime)
    return "UNKNOWN"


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
            profile = await get_or_create_risk_profile(db, user_id)
            cap = (
                profile.capital_inr.quantize(Decimal("0.01"))
                if profile.capital_inr > Decimal("0")
                else settings.initial_capital_inr.quantize(Decimal("0.01"))
            )
            # INSERT ... ON CONFLICT DO NOTHING: a concurrent first call may win
            # the unique-per-user race; neither side errors or rolls back, so
            # already-loaded objects in the session stay valid.
            insert_fn = pg_insert if db.bind is not None and db.bind.dialect.name == "postgresql" else sqlite_insert
            await db.execute(
                insert_fn(PaperAccount)
                .values(
                    user_id=user_id,
                    initial_capital_inr=cap,
                    cash_balance_inr=cap,
                    reserved_margin_inr=Decimal("0.00"),
                    realized_pnl_inr=Decimal("0.00"),
                    total_charges_inr=Decimal("0.00"),
                )
                .on_conflict_do_nothing(index_elements=["user_id"])
            )
            acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
            if acc is None:  # pragma: no cover - row must exist after upsert
                raise RuntimeError("PaperAccount upsert did not produce a row")
        return acc

    async def _update_daily_risk_after_close(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        profile: RiskProfile,
        realized_delta: Decimal,
        basket_id: uuid.UUID | None = None,
    ) -> None:
        await record_daily_realized_pnl(
            db,
            user_id=user_id,
            profile=profile,
            execution_mode="PAPER",
            realized_delta=realized_delta,
            basket_id=basket_id,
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
        trailing_sl_pct: Decimal | None = None,
        strategy_code: str = "MANUAL_PAPER",
        holding_mode: str = "INTRADAY",
    ) -> dict[str, Any]:
        settings = get_settings()
        acc = await self.get_or_create_account(db, user_id)
        profile = await get_or_create_risk_profile(db, user_id)
        inst: Instrument = await self.market_svc.get_instrument(db, trading_symbol)

        quote = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
        leg_stale_ms = (
            max(settings.market_data_stale_ms, 20_000)
            if inst.instrument_type in {"OPTSTK", "OPTIDX"}
            else settings.market_data_stale_ms
        )
        qual = validate_quote_quality(quote, max_stale_ms=leg_stale_ms)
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

        entry_px = (
            limit_price
            if (order_type == "LIMIT" and limit_price)
            else ((quote.ask_price or quote.ltp) if side.upper() == "BUY" else (quote.bid_price or quote.ltp))
        )
        if side.upper() == "BUY":
            sl_px = stop_loss_price or max(Decimal("0.05"), round_to_tick(entry_px * Decimal("0.80")))
            tgt_px = target_price or round_to_tick(entry_px * Decimal("1.35"))
        else:
            sl_px = stop_loss_price or round_to_tick(entry_px * Decimal("1.20"))
            tgt_px = target_price or max(Decimal("0.05"), round_to_tick(entry_px * Decimal("0.65")))

        today_ist = utc_now().astimezone(IST).date()
        daily_snap = await db.scalar(
            select(DailyRiskSnapshot).where(
                DailyRiskSnapshot.user_id == user_id,
                DailyRiskSnapshot.trading_date == today_ist,
                DailyRiskSnapshot.execution_mode == "PAPER",
            )
        )

        open_baskets_count = await count_open_baskets(
            db, user_id=user_id, execution_mode="PAPER", paper_account_id=acc.id
        )
        live_state = await compute_live_risk_state(
            db,
            broker=self.broker,
            user_id=user_id,
            execution_mode="PAPER",
            profile=profile,
        )
        stress_per_lot: Decimal | None = None
        if side.upper() == "SELL":
            spot_ref = (
                inst.strike_price if (inst.strike_price is not None and inst.strike_price > Decimal("0")) else quote.ltp
            )
            stress_per_lot = compute_stress_loss_per_lot(
                legs=[
                    OptionLegSpec(
                        option_type=inst.option_type or "CE",
                        side="SELL",
                        strike=inst.strike_price or entry_px,
                        premium=entry_px,
                        quantity=inst.lot_size,
                    )
                ],
                spot_price=max(Decimal("1.00"), spot_ref),
                estimated_charges_inr=Decimal("25.00"),
            )

        dq_single = await compute_symbol_data_quality(
            db,
            instrument=inst,
            symbol=inst.trading_symbol,
            quote=quote,
            max_stale_ms=leg_stale_ms,
            max_spread_pct=profile.max_bid_ask_spread_pct,
        )
        await apply_due_risk_limit_updates(db, profile, today_ist=today_ist)
        dd_paper = compute_drawdown_ladder_state(
            current_equity_inr=live_state.broker_equity_inr,
            peak_equity_inr=profile.peak_equity_inr,
            peak_drawdown_halved=profile.peak_drawdown_halved,
            daily_pnl_inr=live_state.today_realized_pnl_inr + live_state.today_unrealized_pnl_inr,
            weekly_pnl_inr=live_state.weekly_realized_pnl_inr + live_state.today_unrealized_pnl_inr,
        )
        profile.peak_equity_inr = dd_paper["peak_equity_inr"]
        profile.peak_drawdown_halved = bool(dd_paper["peak_drawdown_halved"])
        p_corr = await get_correlation_matrix_safe(db, self.broker)

        # Deterministic pre-trade risk check
        risk_out = DeterministicRiskEngine().evaluate(
            profile,
            RiskEvaluationInput(
                user_id=user_id,
                execution_mode="PAPER",
                underlying_name=inst.underlying_name,
                trading_symbol=inst.trading_symbol,
                instrument_active=inst.is_active,
                is_eligible_fno=inst.is_eligible_fno or inst.instrument_type == "EQ",
                is_equity_cash=(inst.instrument_type == "EQ"),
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
                broker_equity_inr=live_state.broker_equity_inr,
                required_margin_per_lot_inr=(
                    (entry_px * Decimal(inst.lot_size)).quantize(Decimal("0.01"))
                    if side.upper() == "BUY"
                    else max(
                        Decimal("18000.00"),
                        (entry_px * Decimal(inst.lot_size) * Decimal("3.5")).quantize(Decimal("0.01")),
                    )
                ),
                margin_is_estimated=True,
                stress_loss_per_lot_inr=stress_per_lot,
                estimated_charges_per_lot_inr=Decimal("25.00"),
                today_realized_pnl_inr=daily_snap.realized_pnl_inr if daily_snap else Decimal("0.00"),
                today_unrealized_pnl_inr=live_state.today_unrealized_pnl_inr,
                weekly_realized_pnl_inr=live_state.weekly_realized_pnl_inr,
                open_positions_count=open_baskets_count,
                open_exposure_inr=acc.reserved_margin_inr,
                open_remaining_max_loss_inr=live_state.open_remaining_max_loss_inr,
                open_symbols=[p.trading_symbol for p in open_positions],
                consecutive_losses=daily_snap.consecutive_losses if daily_snap else 0,
                daily_lockout=bool(daily_snap.daily_lockout_triggered) if daily_snap else False,
                weekly_lockout=live_state.weekly_lockout,
                data_quality_score=dq_single.overall_score,
                data_quality_issues=dq_single.issues,
                require_data_quality_score=True,
                strategy_code=strategy_code,
                strategy_sleeve=classify_strategy_sleeve(strategy_code=strategy_code, trading_style=holding_mode),
                is_short_vol=is_short_vol_strategy(
                    strategy_code=strategy_code, side=side, is_defined_risk=(side.upper() == "BUY")
                ),
                open_risk_items=live_state.open_risk_items,
                portfolio_correlation_matrix=p_corr,
                portfolio_net_delta=live_state.net_delta,
                portfolio_net_gamma=live_state.net_gamma,
                portfolio_net_vega=live_state.net_vega,
                portfolio_net_theta=live_state.net_theta,
                portfolio_spot_ref_price=live_state.spot_ref_price,
                enforce_drawdown_ladder=True,
            ),
            max_stale_ms=leg_stale_ms,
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
                dedup_key=f"paper-reject-{inst.trading_symbol}-{utc_now().strftime('%Y%m%d%H%M')}",
            )
            await db.commit()
            raise SafetyViolationError(
                f"Risk check failed: {', '.join(risk_out.failed_rules)}",
                code="RISK_REJECTED",
                details={"failed_rules": risk_out.failed_rules, "checks": risk_out.check_results},
            )

        requested_qty = min(lots * inst.lot_size, risk_out.computed_quantity)
        normalized_holding = holding_mode.upper() if holding_mode.upper() in {"INTRADAY", "SWING"} else "INTRADAY"
        order = PaperOrder(
            paper_account_id=acc.id,
            exchange=inst.exchange,
            holding_mode=normalized_holding,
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
            metadata_payload={
                "strategy_code": strategy_code,
                "lot_size": inst.lot_size,
                "holding_mode": normalized_holding,
            },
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
            slip_pts = round_to_tick(base_px * (self.slippage_bps / Decimal("10000")))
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
            lots_cnt = max(1, fill_qty // max(1, inst.lot_size))
            reserved_amt = (
                notional
                if side.upper() == "BUY"
                else max(Decimal("18000.00") * Decimal(lots_cnt), notional * Decimal("3.5")).quantize(Decimal("0.01"))
            )
            acc.cash_balance_inr = (acc.cash_balance_inr - charges).quantize(Decimal("0.01"))
            acc.reserved_margin_inr = (acc.reserved_margin_inr + reserved_amt).quantize(Decimal("0.01"))
            acc.total_charges_inr = (acc.total_charges_inr + charges).quantize(Decimal("0.01"))

            pos = PaperPosition(
                paper_account_id=acc.id,
                underlying_name=inst.underlying_name,
                strategy_code=strategy_code,
                exchange=inst.exchange,
                holding_mode=normalized_holding,
                trading_symbol=inst.trading_symbol,
                symbol_token=inst.token,
                expiry_date=inst.expiry_date,
                side=side.upper(),
                quantity=fill_qty,
                initial_quantity=fill_qty,
                lot_size=inst.lot_size,
                average_entry_price=fill_px,
                current_price=fill_px,
                initial_stop_loss_price=sl_px,
                stop_loss_price=sl_px,
                target_price=tgt_px,
                highest_favorable_price=fill_px,
                trailing_sl_pct=trailing_sl_pct,
                reserved_margin_inr=reserved_amt,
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
        update_daily_risk: bool = True,
    ) -> dict[str, Any]:
        async with acquire_position_lock(user_id, position_id) as acquired:
            if not acquired:
                raise SafetyViolationError("Paper position exit already in progress", code="POSITION_CLOSED")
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

            cas = await db.execute(
                update(PaperPosition)
                .where(
                    PaperPosition.id == pos.id,
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.status == "OPEN",
                )
                .values(status="CLOSING")
            )
            if (cast("CursorResult[Any]", cas).rowcount or 0) == 0:
                raise SafetyViolationError("Paper position is already closed", code="POSITION_CLOSED")
            pos.status = "CLOSING"

            if exit_price_override is not None:
                exit_px = exit_price_override
            else:
                exchange = pos.exchange or "NFO"
                quote = await self.broker.get_quote(exchange, pos.symbol_token, pos.trading_symbol)
                base_px = (quote.bid_price or quote.ltp) if pos.side == "BUY" else (quote.ask_price or quote.ltp)
                slip_pts = round_to_tick(base_px * (self.slippage_bps / Decimal("10000")))
                exit_px = (
                    max(Decimal("0.05"), base_px - slip_pts) if pos.side.upper() == "BUY" else (base_px + slip_pts)
                )

            entry_charges = calculate_option_trade_charges(
                side=pos.side,
                price=pos.average_entry_price,
                quantity=pos.quantity,
            ).total_charges_inr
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
            # Cash balance already deducted entry_charges when the order filled; net_pnl includes both legs' charges.
            cash_delta = (gross_pnl - exit_charges).quantize(Decimal("0.01"))
            total_charges = (entry_charges + exit_charges).quantize(Decimal("0.01"))
            net_pnl = (gross_pnl - total_charges).quantize(Decimal("0.01"))

            entry_notional = (pos.average_entry_price * Decimal(pos.quantity)).quantize(Decimal("0.01"))
            if pos.basket_id is not None:
                margin_to_release = pos.reserved_margin_inr
            else:
                margin_to_release = (
                    pos.reserved_margin_inr if pos.reserved_margin_inr > Decimal("0.00") else entry_notional
                )
            acc.reserved_margin_inr = max(Decimal("0.00"), acc.reserved_margin_inr - margin_to_release)
            acc.cash_balance_inr = (acc.cash_balance_inr + cash_delta).quantize(Decimal("0.01"))
            acc.realized_pnl_inr = (acc.realized_pnl_inr + net_pnl).quantize(Decimal("0.01"))
            acc.total_charges_inr = (acc.total_charges_inr + exit_charges).quantize(Decimal("0.01"))

            pos.reserved_margin_inr = Decimal("0.00")
            pos.current_price = exit_px
            pos.realized_pnl_inr = (pos.realized_pnl_inr + net_pnl).quantize(Decimal("0.01"))
            pos.unrealized_pnl_inr = Decimal("0.00")
            pos.status = "CLOSED"
            pos.exit_reason = exit_reason
            pos.closed_at = utc_now()

            db.add(
                PaperPositionEvent(
                    paper_position_id=pos.id,
                    event_type=exit_reason,
                    trigger_price=exit_px,
                    pnl_inr=net_pnl,
                    details=f"Closed {pos.quantity} qty @ ₹{exit_px} ({exit_reason}; charges ₹{total_charges})",
                )
            )

            resolved_underlying = pos.underlying_name
            if not resolved_underlying:
                inst_row = await db.scalar(select(Instrument).where(Instrument.trading_symbol == pos.trading_symbol))
                resolved_underlying = inst_row.underlying_name if inst_row else pos.trading_symbol[:5]

            market_regime = await _resolve_latest_regime(db, resolved_underlying)
            outcome = "WIN" if net_pnl > Decimal("0") else ("LOSS" if net_pnl < Decimal("0") else "BREAKEVEN")
            await record_journal_entry(
                db,
                user_id=user_id,
                execution_mode="PAPER",
                underlying_name=resolved_underlying,
                trading_symbol=pos.trading_symbol,
                strategy_code=pos.strategy_code or "PAPER_EXECUTION",
                market_regime=market_regime,
                outcome_status=outcome,
                net_pnl_inr=net_pnl,
                charges_inr=total_charges,
                entry_ts=pos.opened_at,
                exit_ts=pos.closed_at,
                decision_snapshot={
                    "basket_id": str(pos.basket_id) if pos.basket_id else None,
                    "side": pos.side,
                    # Exact position link for the Trade Review Coach.
                    "paper_position_id": str(pos.id),
                },
                notes=exit_reason,
            )
            if update_daily_risk:
                await self._update_daily_risk_after_close(
                    db, user_id=user_id, profile=profile, realized_delta=net_pnl, basket_id=pos.basket_id
                )
            await self.notifier.emit(
                db,
                user_id=user_id,
                event_type=NotificationType.POSITION_EXITED,
                severity="INFO",
                title=f"Paper Position Exited: {pos.trading_symbol}",
                message=f"{pos.trading_symbol} closed @ ₹{exit_px} ({exit_reason}) · Net P&L ₹{net_pnl}",
                dedup_key=f"paper-exit-{pos.id}",
                payload={
                    "mode": "PAPER",
                    "instrument": resolved_underlying,
                    "trading_symbol": pos.trading_symbol,
                    "strategy_code": pos.strategy_code,
                    "exit_reason": exit_reason,
                    "exit_price": str(exit_px),
                    "net_pnl_inr": str(net_pnl),
                },
            )
            await db.commit()
            return {
                "position_id": str(pos.id),
                "status": pos.status,
                "exit_price": str(exit_px),
                "net_pnl_inr": str(net_pnl),
                "exit_reason": exit_reason,
            }

    @staticmethod
    def compute_position_mtm(
        *,
        side: str,
        quantity: int,
        average_entry_price: Decimal,
        current_price: Decimal,
    ) -> Decimal:
        """Compute quantized unrealized MTM in INR for an open option/futures/equity leg."""
        is_buy = side.upper() == "BUY"
        diff = (current_price - average_entry_price) if is_buy else (average_entry_price - current_price)
        return (diff * Decimal(quantity)).quantize(Decimal("0.01"))

    async def _resolve_open_position_ltps(
        self,
        db: AsyncSession,
        positions: Sequence[PaperPosition],
        *,
        sync_metadata: bool = False,
    ) -> dict[uuid.UUID, Decimal]:
        """Resolve latest LTP per open paper position without writing quotes to SQLite."""
        if not positions:
            return {}

        tokens = [p.symbol_token for p in positions if p.symbol_token]
        symbols = [p.trading_symbol.upper() for p in positions]
        insts = (
            await db.scalars(
                select(Instrument).where(
                    Instrument.is_active.is_(True),
                    (Instrument.token.in_(tokens) | func.upper(Instrument.trading_symbol).in_(symbols)),
                )
            )
        ).all()
        by_tok = {i.token: i for i in insts}
        by_sym = {i.trading_symbol.upper(): i for i in insts}

        pos_inst_map: dict[uuid.UUID, Instrument] = {}
        for p in positions:
            inst = by_tok.get(p.symbol_token) or by_sym.get(p.trading_symbol.upper())
            if inst is not None:
                pos_inst_map[p.id] = inst
                if sync_metadata:
                    p.symbol_token = inst.token
                    p.exchange = inst.exchange

        unique_insts = list({(inst.exchange, inst.token): inst for inst in pos_inst_map.values()}.values())
        if unique_insts and getattr(self.broker, "adapter_name", "mock") == "angel_one":
            from app.market_data.ingestion.streamer import live_streamer

            await live_streamer.ensure_instruments_subscribed(unique_insts)
        batch_failed = False
        quotes_map: dict[tuple[str, str], BrokerQuote] = {}
        if unique_insts:
            try:
                quotes_map = await self.market_svc._fetch_quotes_map(unique_insts)
            except Exception:
                batch_failed = True

        live_ltps: dict[uuid.UUID, Decimal] = {}
        for pos in positions:
            matched_inst = pos_inst_map.get(pos.id)
            exchange = (matched_inst.exchange if matched_inst else pos.exchange) or "NFO"
            token = matched_inst.token if matched_inst else pos.symbol_token
            quote = quotes_map.get((exchange, token))
            if quote is None and matched_inst is None and token and not batch_failed:
                try:
                    quote = await self.broker.get_quote(exchange, token, pos.trading_symbol)
                except Exception:
                    quote = None
            if quote is not None and quote.ltp > Decimal("0"):
                live_ltps[pos.id] = quote.ltp
        return live_ltps

    async def get_open_positions_live_overlay(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        *,
        acc: PaperAccount | None = None,
        positions: Sequence[PaperPosition] | None = None,
    ) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
        """Read-only live (ltp, unrealized_pnl_inr) map for open paper positions."""
        if positions is not None:
            open_rows = [p for p in positions if getattr(p, "status", "OPEN") == "OPEN"]
        else:
            target_acc = acc or await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
            if target_acc is None:
                return {}
            open_rows = list(
                (
                    await db.scalars(
                        select(PaperPosition).where(
                            PaperPosition.paper_account_id == target_acc.id,
                            PaperPosition.status == "OPEN",
                        )
                    )
                ).all()
            )
        if not open_rows:
            return {}

        # Snapshot scalar position fields before async market calls so detached/expired ORM state cannot fail.
        snapshots = [
            (
                p.id,
                p.side,
                p.quantity,
                p.average_entry_price,
                p.current_price,
            )
            for p in open_rows
        ]
        live_ltps = await self._resolve_open_position_ltps(db, open_rows, sync_metadata=False)
        overlay: dict[uuid.UUID, tuple[Decimal, Decimal]] = {}
        for pos_id, side, qty, avg_entry, stored_price in snapshots:
            ltp = live_ltps.get(pos_id, stored_price)
            mtm = self.compute_position_mtm(
                side=side,
                quantity=qty,
                average_entry_price=avg_entry,
                current_price=ltp,
            )
            overlay[pos_id] = (ltp, mtm)
        return overlay

    async def monitor_open_positions(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        now_override_utc=None,
    ) -> list[dict[str, Any]]:
        acc = await self.get_or_create_account(db, user_id)
        positions = (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
        now = now_override_utc or utc_now()
        now_ist = to_ist(now)
        actions: list[dict[str, Any]] = []

        baskets_to_exit_reasons: dict[uuid.UUID, str] = {}
        basket_legs_map: dict[uuid.UUID, list[PaperPosition]] = {}
        live_ltps = await self._resolve_open_position_ltps(db, positions, sync_metadata=True)
        tokens_open = [p.symbol_token for p in positions if p.symbol_token]
        inst_by_tok: dict[str, Instrument] = {}
        if tokens_open:
            inst_by_tok = {
                r.token: r
                for r in (await db.scalars(select(Instrument).where(Instrument.token.in_(tokens_open)))).all()
            }
        spot_by_underlying: dict[str, Decimal | None] = {}
        for p in positions:
            u_key = (p.underlying_name or "").strip().upper()
            if u_key and u_key not in spot_by_underlying:
                spot_by_underlying[u_key] = None
                with contextlib.suppress(Exception):
                    s_inst = await self.market_svc.get_instrument(db, u_key)
                    s_q = await self.broker.get_quote(s_inst.exchange, s_inst.token, s_inst.trading_symbol)
                    if s_q.ltp > Decimal("0"):
                        spot_by_underlying[u_key] = s_q.ltp

        def _leg_meta(pos_row: PaperPosition) -> dict[str, Any]:
            inst_r = inst_by_tok.get(pos_row.symbol_token)
            opt_t = inst_r.option_type if inst_r else None
            if not opt_t:
                opt_t = (
                    "CE"
                    if pos_row.trading_symbol.endswith("CE")
                    else ("PE" if pos_row.trading_symbol.endswith("PE") else "")
                )
            return {
                "side": pos_row.side,
                "option_type": opt_t,
                "strike_price": inst_r.strike_price if inst_r else None,
                "expiry_date": pos_row.expiry_date or (inst_r.expiry_date if inst_r else None),
                "quantity": pos_row.quantity,
                "entry_price": pos_row.average_entry_price,
                "current_price": pos_row.current_price,
            }

        for pos in positions:
            ltp = live_ltps.get(pos.id)
            if ltp is None:
                continue
            pos.current_price = ltp
            is_buy = pos.side.upper() == "BUY"
            pos.unrealized_pnl_inr = self.compute_position_mtm(
                side=pos.side,
                quantity=pos.quantity,
                average_entry_price=pos.average_entry_price,
                current_price=ltp,
            )

            if pos.basket_id is not None:
                basket_legs_map.setdefault(pos.basket_id, []).append(pos)
                if pos.expiry_date and pos.expiry_date < now_ist.date():
                    baskets_to_exit_reasons.setdefault(pos.basket_id, "BASKET_EXPIRY_SETTLEMENT")
                elif evaluate_0dte_flatten_due(pos.expiry_date, now_ist):
                    baskets_to_exit_reasons.setdefault(pos.basket_id, "ZERO_DTE_1515_FLATTEN")
                elif pos.expiry_date == now_ist.date() and now_ist.time() >= NSE_EXPIRY_POSITION_FLATTEN:
                    baskets_to_exit_reasons.setdefault(pos.basket_id, "BASKET_EXPIRY_EOD")
                elif pos.holding_mode.upper() != "SWING" and now_ist.time() >= NSE_INTRADAY_SQUAREOFF:
                    baskets_to_exit_reasons.setdefault(pos.basket_id, "BASKET_EOD_SQUAREOFF")
                continue

            sl_hit = pos.stop_loss_price is not None and (
                (is_buy and ltp <= pos.stop_loss_price) or ((not is_buy) and ltp >= pos.stop_loss_price)
            )
            tgt_hit = pos.target_price is not None and (
                (is_buy and ltp >= pos.target_price) or ((not is_buy) and ltp <= pos.target_price)
            )

            # Update HFP, +1R breakeven, profit floor, and trailing SL only when current tick did not breach SL/target
            if not sl_hit and not tgt_hit:
                fav = pos.highest_favorable_price or pos.average_entry_price
                if is_buy and ltp > fav:
                    pos.highest_favorable_price = ltp
                    fav = ltp
                elif (not is_buy) and ltp < fav:
                    pos.highest_favorable_price = ltp
                    fav = ltp

                # Progressive 4-Stage Profit Lock (strictly monotonic: SL never widens loss)
                init_sl = (
                    pos.initial_stop_loss_price if pos.initial_stop_loss_price is not None else pos.stop_loss_price
                )
                charge_pad = max(Decimal("0.05"), round_to_tick(pos.average_entry_price * Decimal("0.0025")))
                if init_sl is not None:
                    init_risk = abs(pos.average_entry_price - init_sl)
                    if init_risk > Decimal("0"):
                        # Stage 1: +0.55R Half-Risk Cut (halves worst-case stop loss early)
                        if is_buy and ltp >= pos.average_entry_price + (init_risk * Decimal("0.55")):
                            half_sl = max(
                                Decimal("0.05"),
                                round_to_tick(pos.average_entry_price - (init_risk * Decimal("0.45"))),
                            )
                            if pos.stop_loss_price is None or half_sl > pos.stop_loss_price:
                                pos.stop_loss_price = half_sl
                        elif (not is_buy) and ltp <= pos.average_entry_price - (init_risk * Decimal("0.55")):
                            half_sl = round_to_tick(pos.average_entry_price + (init_risk * Decimal("0.45")))
                            if pos.stop_loss_price is None or half_sl < pos.stop_loss_price:
                                pos.stop_loss_price = half_sl

                        # Stage 2: +0.90R Breakeven + Charges Lock
                        if not pos.breakeven_triggered:
                            if is_buy and ltp >= pos.average_entry_price + (init_risk * Decimal("0.90")):
                                be_px = round_to_tick(pos.average_entry_price + charge_pad)
                                if pos.stop_loss_price is None or pos.stop_loss_price < be_px:
                                    pos.stop_loss_price = be_px
                                    pos.breakeven_triggered = True
                            elif (not is_buy) and ltp <= pos.average_entry_price - (init_risk * Decimal("0.90")):
                                be_px = max(Decimal("0.05"), round_to_tick(pos.average_entry_price - charge_pad))
                                if pos.stop_loss_price is None or pos.stop_loss_price > be_px:
                                    pos.stop_loss_price = be_px
                                    pos.breakeven_triggered = True

                # Stages 3 & 4: Target-distance ratchets (60% -> +35% floor, 85% -> +65% floor)
                if pos.target_price is not None:
                    tgt_dist = abs(pos.target_price - pos.average_entry_price)
                    if tgt_dist > Decimal("0"):
                        if is_buy:
                            if ltp >= pos.average_entry_price + (tgt_dist * Decimal("0.85")):
                                lock_px = round_to_tick(pos.average_entry_price + (tgt_dist * Decimal("0.65")))
                                if pos.stop_loss_price is None or lock_px > pos.stop_loss_price:
                                    pos.stop_loss_price = lock_px
                                    pos.breakeven_triggered = True
                            elif ltp >= pos.average_entry_price + (tgt_dist * Decimal("0.60")):
                                lock_px = round_to_tick(pos.average_entry_price + (tgt_dist * Decimal("0.35")))
                                if pos.stop_loss_price is None or lock_px > pos.stop_loss_price:
                                    pos.stop_loss_price = lock_px
                                    pos.breakeven_triggered = True
                        else:
                            if ltp <= pos.average_entry_price - (tgt_dist * Decimal("0.85")):
                                lock_px = max(
                                    Decimal("0.05"),
                                    round_to_tick(pos.average_entry_price - (tgt_dist * Decimal("0.65"))),
                                )
                                if pos.stop_loss_price is None or lock_px < pos.stop_loss_price:
                                    pos.stop_loss_price = lock_px
                                    pos.breakeven_triggered = True
                            elif ltp <= pos.average_entry_price - (tgt_dist * Decimal("0.60")):
                                lock_px = max(
                                    Decimal("0.05"),
                                    round_to_tick(pos.average_entry_price - (tgt_dist * Decimal("0.35"))),
                                )
                                if pos.stop_loss_price is None or lock_px < pos.stop_loss_price:
                                    pos.stop_loss_price = lock_px
                                    pos.breakeven_triggered = True

                # Trailing stop-loss activates ONLY after breakeven has been secured
                if pos.breakeven_triggered and pos.trailing_sl_pct is not None and pos.trailing_sl_pct > Decimal("0"):
                    trail_frac = pos.trailing_sl_pct / Decimal("100")
                    if is_buy:
                        new_sl = max(Decimal("0.05"), round_to_tick(fav * (Decimal("1") - trail_frac)))
                        if pos.stop_loss_price is None or new_sl > pos.stop_loss_price:
                            pos.stop_loss_price = new_sl
                    else:
                        new_sl = round_to_tick(fav * (Decimal("1") + trail_frac))
                        if pos.stop_loss_price is None or new_sl < pos.stop_loss_price:
                            pos.stop_loss_price = new_sl

            reason: str | None = None
            est_mtm = self.compute_position_mtm(
                side=pos.side,
                quantity=pos.quantity,
                average_entry_price=pos.average_entry_price,
                current_price=ltp,
            )
            if sl_hit:
                reason = "STOP_LOSS_TRIGGERED"
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.STOP_LOSS_TRIGGERED,
                    severity="WARNING",
                    title="Paper Stop-Loss Triggered",
                    message=f"{pos.trading_symbol} hit SL @ ₹{ltp} · Est. P&L ₹{est_mtm}",
                    dedup_key=f"sl-{pos.id}",
                    payload={
                        "instrument": pos.underlying_name,
                        "trading_symbol": pos.trading_symbol,
                        "net_pnl_inr": str(est_mtm),
                        "mode": "PAPER",
                    },
                )
            elif tgt_hit:
                reason = "TARGET_REACHED"
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.TARGET_REACHED,
                    title="Paper Target Reached",
                    message=f"{pos.trading_symbol} hit target @ ₹{ltp} · Est. P&L ₹{est_mtm}",
                    dedup_key=f"tgt-{pos.id}",
                    payload={
                        "instrument": pos.underlying_name,
                        "trading_symbol": pos.trading_symbol,
                        "net_pnl_inr": str(est_mtm),
                        "mode": "PAPER",
                    },
                )
            elif pos.expiry_date and pos.expiry_date < now_ist.date():
                reason = "EXPIRY_SETTLEMENT"
            elif evaluate_0dte_flatten_due(pos.expiry_date, now_ist):
                reason = "ZERO_DTE_1515_FLATTEN"
            elif pos.expiry_date == now_ist.date() and now_ist.time() >= NSE_EXPIRY_POSITION_FLATTEN:
                reason = "EXPIRY_DAY_SQUAREOFF"
            elif pos.holding_mode.upper() != "SWING" and now_ist.time() >= NSE_INTRADAY_SQUAREOFF:
                reason = "SESSION_EOD_SQUAREOFF"
            else:
                roll_hit = evaluate_monthly_roll_exit(
                    holding_mode=pos.holding_mode,
                    expiry_date=pos.expiry_date,
                    opened_at_utc=pos.opened_at,
                    now_ist=now_ist,
                    net_pnl_inr=pos.unrealized_pnl_inr,
                    net_credit_inr=(pos.average_entry_price * Decimal(pos.quantity)) if not is_buy else Decimal("0.00"),
                )
                if roll_hit:
                    reason = roll_hit

            if reason is None and pos.stop_loss_price is not None and pos.initial_stop_loss_price is not None:
                initial_dist = abs(pos.average_entry_price - pos.initial_stop_loss_price)
                remaining_dist = abs(ltp - pos.stop_loss_price)
                if initial_dist > Decimal("0") and remaining_dist <= initial_dist * Decimal("0.20"):
                    await self.notifier.emit(
                        db,
                        user_id=user_id,
                        event_type=NotificationType.NEAR_STOP_LOSS,
                        severity="WARNING",
                        title="Paper Position Near Stop-Loss",
                        message=(
                            f"{pos.trading_symbol} is within 20% of its stop-loss "
                            f"(LTP ₹{ltp}, SL ₹{pos.stop_loss_price}) · Est. P&L ₹{est_mtm}"
                        ),
                        dedup_key=f"near-sl-{pos.id}-{now_ist.date().isoformat()}",
                        payload={
                            "instrument": pos.underlying_name,
                            "trading_symbol": pos.trading_symbol,
                            "paper_position_id": str(pos.id),
                            "net_pnl_inr": str(est_mtm),
                            "mode": "PAPER",
                        },
                    )

            if reason:
                try:
                    exit_override: Decimal | None = None
                    if reason == "STOP_LOSS_TRIGGERED" and pos.stop_loss_price is not None:
                        # Broker SL-M parity: fill at the gapped executable price,
                        # never better than the stop.
                        _q = await self.broker.get_quote(pos.exchange or "NFO", pos.symbol_token, pos.trading_symbol)
                        exit_override = simulate_broker_sl_fill(
                            side=pos.side,
                            stop_price=pos.stop_loss_price,
                            bid_price=_q.bid_price,
                            ask_price=_q.ask_price,
                            ltp=ltp,
                            slippage_bps=self.slippage_bps,
                        )
                    closed = await self.exit_position(
                        db,
                        user_id=user_id,
                        position_id=pos.id,
                        exit_price_override=exit_override,
                        exit_reason=reason,
                    )
                    actions.append(closed)
                except SafetyViolationError as exc:
                    if exc.code != "POSITION_CLOSED":
                        raise

        for b_id, legs in basket_legs_map.items():
            if b_id in baskets_to_exit_reasons:
                continue
            head_leg = legs[0]
            net_mtm = sum((leg.unrealized_pnl_inr for leg in legs), Decimal("0.00"))
            b_sl = next((leg.basket_stop_loss_inr for leg in legs if leg.basket_stop_loss_inr is not None), None)
            b_tgt = next((leg.basket_target_inr for leg in legs if leg.basket_target_inr is not None), None)

            # Track peak favorable basket MTM in INR on head_leg.highest_favorable_price
            prev_peak = (
                head_leg.highest_favorable_price
                if (head_leg.highest_favorable_price is not None and head_leg.highest_favorable_price > Decimal("0"))
                else Decimal("0.00")
            )
            if head_leg.breakeven_triggered is False and prev_peak == head_leg.average_entry_price:
                # Fresh basket initializes highest_favorable_price to fill_px; reset peak on first MTM tick
                prev_peak = Decimal("0.00")
            peak_mtm = max(prev_peak, net_mtm)
            if peak_mtm > Decimal("0.00"):
                head_leg.highest_favorable_price = peak_mtm.quantize(Decimal("0.01"))

            # Stage 1: +0.55R Half-Risk Cut on multi-leg basket
            init_b_sl = head_leg.initial_stop_loss_price
            one_r_trigger = (
                init_b_sl
                if (init_b_sl is not None and init_b_sl > Decimal("0"))
                else (abs(b_sl) if (b_sl is not None and b_sl < Decimal("0")) else None)
            )
            if (
                not head_leg.breakeven_triggered
                and one_r_trigger is not None
                and one_r_trigger > Decimal("0")
                and net_mtm >= (one_r_trigger * Decimal("0.55"))
            ):
                half_loss_floor = -(one_r_trigger * Decimal("0.45")).quantize(Decimal("0.01"))
                if b_sl is None or b_sl < half_loss_floor:
                    b_sl = half_loss_floor
                    for leg in legs:
                        leg.basket_stop_loss_inr = half_loss_floor

            # Stage 2: +0.90R Breakeven + charges floor lock
            if (
                not head_leg.breakeven_triggered
                and one_r_trigger is not None
                and one_r_trigger > Decimal("0")
                and net_mtm >= (one_r_trigger * Decimal("0.90"))
            ):
                be_floor = max(
                    Decimal("60.00"),
                    (b_tgt * Decimal("0.05")).quantize(Decimal("0.01")) if (b_tgt and b_tgt > 0) else Decimal("60.00"),
                )
                if b_sl is None or b_sl < be_floor:
                    b_sl = be_floor
                    for leg in legs:
                        leg.basket_stop_loss_inr = be_floor
                        leg.breakeven_triggered = True

            # Stage 3 & 4: Dynamic peak-MTM ratchets at 60% and 85% of target
            if b_tgt is not None and b_tgt > Decimal("0"):
                if net_mtm >= (b_tgt * Decimal("0.85")):
                    trailing_floor = max(
                        (b_tgt * Decimal("0.55")).quantize(Decimal("0.01")),
                        (peak_mtm * Decimal("0.72")).quantize(Decimal("0.01")),
                    )
                    if b_sl is None or b_sl < trailing_floor:
                        b_sl = trailing_floor
                        for leg in legs:
                            leg.basket_stop_loss_inr = trailing_floor
                            leg.breakeven_triggered = True
                elif net_mtm >= (b_tgt * Decimal("0.60")):
                    trailing_floor = max(
                        (b_tgt * Decimal("0.25")).quantize(Decimal("0.01")),
                        (peak_mtm * Decimal("0.55")).quantize(Decimal("0.01")),
                    )
                    if b_sl is None or b_sl < trailing_floor:
                        b_sl = trailing_floor
                        for leg in legs:
                            leg.basket_stop_loss_inr = trailing_floor
                            leg.breakeven_triggered = True
            if b_sl is not None and net_mtm <= b_sl:
                baskets_to_exit_reasons[b_id] = "BASKET_STOP_LOSS_TRIGGERED"
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.STOP_LOSS_TRIGGERED,
                    severity="WARNING",
                    title="Paper Basket Stop-Loss Triggered",
                    message=f"Basket {str(b_id)[:8]} MTM ₹{net_mtm} hit SL ₹{b_sl}",
                    dedup_key=f"bsl-{b_id}",
                )
            elif b_tgt is not None and net_mtm >= b_tgt:
                baskets_to_exit_reasons[b_id] = "BASKET_TARGET_REACHED"
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.TARGET_REACHED,
                    title="Paper Basket Target Reached",
                    message=f"Basket {str(b_id)[:8]} MTM ₹{net_mtm} reached ₹{b_tgt}",
                    dedup_key=f"btgt-{b_id}",
                )
            else:
                b_legs_meta = [_leg_meta(leg) for leg in legs]
                b_credit = compute_basket_net_credit_inr(b_legs_meta)
                b_roll = evaluate_monthly_roll_exit(
                    holding_mode=head_leg.holding_mode,
                    expiry_date=head_leg.expiry_date,
                    opened_at_utc=head_leg.opened_at,
                    now_ist=now_ist,
                    net_pnl_inr=net_mtm,
                    net_credit_inr=b_credit,
                )
                b_spot = spot_by_underlying.get((head_leg.underlying_name or "").strip().upper())
                b_prem_exit = evaluate_premium_exit_discipline(
                    strategy_code=head_leg.strategy_code,
                    legs_meta=b_legs_meta,
                    spot_price=b_spot,
                    net_pnl_inr=net_mtm,
                    now_ist=now_ist,
                )
                if b_roll is not None:
                    baskets_to_exit_reasons[b_id] = b_roll
                elif b_prem_exit is not None:
                    rolled = False
                    if (
                        get_settings().condor_adjustment_enabled
                        and b_prem_exit in {"SHORT_STRIKE_TOUCH_EXIT", "SHORT_LEG_DELTA_BREACH_EXIT"}
                        and len(legs) == 4
                    ):
                        rolled = await self._try_condor_adjustment(
                            db, user_id=user_id, basket_id=b_id, legs=legs, legs_meta=b_legs_meta, spot=b_spot
                        )
                    if not rolled:
                        baskets_to_exit_reasons[b_id] = b_prem_exit

        for b_id, b_reason in baskets_to_exit_reasons.items():
            actions.append(await self.exit_basket(db, user_id=user_id, basket_id=b_id, exit_reason=b_reason))
        await db.commit()
        if positions:
            payload = {"updated": len(positions), "closed": len(actions)}
            await publish_ws_event(
                f"user:{user_id}:positions",
                "PAPER_POSITION_MTM",
                payload,
            )
        return actions

    async def submit_basket(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        legs: list[dict[str, Any]],
        lots: int = 1,
        strategy_code: str = "MULTI_LEG_PAPER",
        holding_mode: str = "INTRADAY",
        basket_stop_loss_inr: Decimal | None = None,
        basket_target_inr: Decimal | None = None,
    ) -> dict[str, Any]:
        """Submit a hedged multi-leg option basket in Paper mode (buy wings first, single hedged margin)."""
        if not legs:
            raise SafetyViolationError("Basket requires at least one option leg", code="EMPTY_BASKET")
        settings = get_settings()
        acc = await self.get_or_create_account(db, user_id)
        profile = await get_or_create_risk_profile(db, user_id)
        today_ist = utc_now().astimezone(IST).date()

        resolved: list[tuple[Instrument, Any, str, Decimal, int]] = []
        payoff_specs: list[OptionLegSpec] = []
        margin_reqs: list[MarginLegRequest] = []
        for raw_leg in legs:
            inst = await self.market_svc.get_instrument(db, str(raw_leg["trading_symbol"]))
            quote = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
            leg_stale_ms = (
                max(settings.market_data_stale_ms, 20_000)
                if inst.instrument_type in {"OPTSTK", "OPTIDX"}
                else settings.market_data_stale_ms
            )
            qual = validate_quote_quality(quote, max_stale_ms=leg_stale_ms)
            if not qual.is_valid:
                raise SafetyViolationError(
                    f"Stale/invalid quote for basket leg {inst.trading_symbol}",
                    code="MARKET_DATA_INVALID",
                )
            side = str(raw_leg["side"]).upper()
            leg_lots = max(1, int(raw_leg.get("lots") or 1))
            leg_qty = inst.lot_size * leg_lots
            px = (quote.ask_price or quote.ltp) if side == "BUY" else (quote.bid_price or quote.ltp)
            resolved.append((inst, quote, side, px, leg_lots))
            payoff_specs.append(
                OptionLegSpec(
                    option_type=inst.option_type or "CE",
                    side=side,
                    strike=inst.strike_price or Decimal("0"),
                    premium=px,
                    quantity=leg_qty,
                )
            )
            margin_reqs.append(
                MarginLegRequest(
                    exchange=inst.exchange,
                    token=inst.token,
                    trading_symbol=inst.trading_symbol,
                    side=side,
                    quantity=leg_qty,
                    price=px,
                )
            )

        total_charges_est = Decimal("25.00") * Decimal(sum(item[4] for item in resolved))
        payoff = analyze_strategy_payoff(payoff_specs, estimated_charges_inr=total_charges_est)
        margin_est = await self.broker.get_margin(margin_reqs)
        first_inst, first_quote, first_side, first_px, _first_lots = resolved[0]
        basket_stale_ms = (
            max(settings.market_data_stale_ms, 20_000)
            if any(item_inst.instrument_type in {"OPTSTK", "OPTIDX"} for item_inst, _, _, _, _ in resolved)
            else settings.market_data_stale_ms
        )
        per_lot_loss = payoff.max_loss_inr
        stress_per_lot: Decimal | None = None
        if not payoff.is_defined_risk:
            spot_ref = (
                first_inst.strike_price
                if (first_inst.strike_price is not None and first_inst.strike_price > Decimal("0"))
                else first_quote.ltp
            )
            stress_per_lot = compute_stress_loss_per_lot(
                legs=payoff_specs,
                spot_price=max(Decimal("1.00"), spot_ref),
                estimated_charges_inr=total_charges_est,
            )
            per_lot_loss = stress_per_lot
        if (
            payoff.max_loss_inr is not None
            and payoff.net_debit_or_credit_inr > Decimal("0")
            and basket_stop_loss_inr is not None
            and basket_stop_loss_inr < Decimal("0")
        ):
            per_lot_sl = abs(basket_stop_loss_inr) / Decimal(max(1, lots))
            guarded_debit_loss = max(
                per_lot_sl * Decimal("1.10"),
                payoff.max_loss_inr * Decimal("0.25"),
            ).quantize(Decimal("0.01"))
            per_lot_loss = min(payoff.max_loss_inr, guarded_debit_loss)

        open_positions = (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
        daily_snap = await db.scalar(
            select(DailyRiskSnapshot).where(
                DailyRiskSnapshot.user_id == user_id,
                DailyRiskSnapshot.trading_date == today_ist,
                DailyRiskSnapshot.execution_mode == "PAPER",
            )
        )
        open_baskets_count = await count_open_baskets(
            db, user_id=user_id, execution_mode="PAPER", paper_account_id=acc.id
        )
        live_state = await compute_live_risk_state(
            db,
            broker=self.broker,
            user_id=user_id,
            execution_mode="PAPER",
            profile=profile,
        )
        dq_basket = await compute_symbol_data_quality(
            db,
            instrument=first_inst,
            symbol=first_inst.trading_symbol,
            quote=first_quote,
            max_stale_ms=basket_stale_ms,
            max_spread_pct=profile.max_bid_ask_spread_pct,
        )
        risk_out = DeterministicRiskEngine().evaluate(
            profile,
            RiskEvaluationInput(
                user_id=user_id,
                execution_mode="PAPER",
                underlying_name=first_inst.underlying_name,
                trading_symbol=first_inst.trading_symbol,
                instrument_active=first_inst.is_active,
                is_eligible_fno=first_inst.is_eligible_fno,
                expiry_date=first_inst.expiry_date or today_ist,
                lot_size=first_inst.lot_size,
                freeze_quantity=first_inst.freeze_quantity,
                side=first_side,
                is_defined_risk=payoff.is_defined_risk,
                is_multi_leg=True,
                entry_price=abs(payoff.net_debit_or_credit_inr / Decimal(max(1, first_inst.lot_size))),
                stop_loss_price=Decimal("1.00"),
                target_price=Decimal("2.00"),
                bid_price=first_quote.bid_price,
                ask_price=first_quote.ask_price,
                live_ltp=first_quote.ltp,
                quote_ts_utc=first_quote.quote_ts_utc,
                quote_provenance="PAPER",
                available_funds_inr=acc.cash_balance_inr - acc.reserved_margin_inr,
                broker_equity_inr=live_state.broker_equity_inr,
                required_margin_per_lot_inr=margin_est.total_margin_inr,
                margin_is_estimated=True,
                max_loss_per_lot_override_inr=per_lot_loss if payoff.is_defined_risk else None,
                stress_loss_per_lot_inr=stress_per_lot,
                today_realized_pnl_inr=daily_snap.realized_pnl_inr if daily_snap else Decimal("0.00"),
                today_unrealized_pnl_inr=live_state.today_unrealized_pnl_inr,
                weekly_realized_pnl_inr=live_state.weekly_realized_pnl_inr,
                open_positions_count=open_baskets_count,
                open_exposure_inr=acc.reserved_margin_inr,
                open_remaining_max_loss_inr=live_state.open_remaining_max_loss_inr,
                open_symbols=[p.trading_symbol for p in open_positions],
                consecutive_losses=daily_snap.consecutive_losses if daily_snap else 0,
                daily_lockout=bool(daily_snap.daily_lockout_triggered) if daily_snap else False,
                weekly_lockout=live_state.weekly_lockout,
                data_quality_score=dq_basket.overall_score,
                data_quality_issues=dq_basket.issues,
                require_data_quality_score=True,
                strategy_code=strategy_code,
                strategy_sleeve=classify_strategy_sleeve(strategy_code=strategy_code, trading_style=holding_mode),
                is_short_vol=is_short_vol_strategy(
                    strategy_code=strategy_code, side=first_side, is_defined_risk=payoff.is_defined_risk
                ),
                open_risk_items=live_state.open_risk_items,
                portfolio_net_delta=live_state.net_delta,
                portfolio_net_gamma=live_state.net_gamma,
                portfolio_net_vega=live_state.net_vega,
                portfolio_net_theta=live_state.net_theta,
                portfolio_spot_ref_price=live_state.spot_ref_price,
                enforce_drawdown_ladder=True,
            ),
            max_stale_ms=basket_stale_ms,
        )
        if not risk_out.passed:
            raise SafetyViolationError(
                f"Basket risk check failed: {', '.join(risk_out.failed_rules)}",
                code="RISK_REJECTED",
                details={"failed_rules": risk_out.failed_rules},
            )

        avail_after_res = acc.cash_balance_inr - acc.reserved_margin_inr
        affordable_lots = (
            max(1, int(avail_after_res // margin_est.total_margin_inr))
            if margin_est.total_margin_inr > Decimal("0")
            else lots
        )
        exec_lots = min(lots, max(1, risk_out.computed_lots), affordable_lots)
        normalized_holding = holding_mode.upper() if holding_mode.upper() in {"INTRADAY", "SWING"} else "INTRADAY"
        per_lot_loss_val = per_lot_loss if per_lot_loss is not None else margin_est.total_margin_inr
        resolved_b_sl = (
            -abs(basket_stop_loss_inr).quantize(Decimal("0.01"))
            if basket_stop_loss_inr is not None
            else -(abs(per_lot_loss_val) * Decimal(exec_lots)).quantize(Decimal("0.01"))
        )
        resolved_b_tgt = (
            abs(basket_target_inr).quantize(Decimal("0.01"))
            if basket_target_inr is not None
            else (
                (payoff.max_profit_inr * Decimal(exec_lots)).quantize(Decimal("0.01"))
                if payoff.max_profit_inr is not None and payoff.max_profit_inr > Decimal("0")
                else (abs(resolved_b_sl) * Decimal("1.5")).quantize(Decimal("0.01"))
            )
        )
        basket_id = uuid.uuid4()
        ordered = sorted(resolved, key=lambda item: 0 if item[2] == "BUY" else 1)
        total_margin_reserved = (margin_est.total_margin_inr * Decimal(exec_lots)).quantize(Decimal("0.01"))
        acc.reserved_margin_inr = (acc.reserved_margin_inr + total_margin_reserved).quantize(Decimal("0.01"))

        leg_summaries: list[dict[str, Any]] = []
        init_b_sl_abs = abs(resolved_b_sl).quantize(Decimal("0.01"))
        for idx, (inst, _quote, side, base_px, leg_lots) in enumerate(ordered):
            qty = exec_lots * leg_lots * inst.lot_size
            slip_pts = round_to_tick(base_px * (self.slippage_bps / Decimal("10000")))
            fill_px = (base_px + slip_pts) if side == "BUY" else max(Decimal("0.05"), base_px - slip_pts)
            charges = calculate_option_trade_charges(side=side, price=fill_px, quantity=qty).total_charges_inr
            acc.cash_balance_inr = (acc.cash_balance_inr - charges).quantize(Decimal("0.01"))
            acc.total_charges_inr = (acc.total_charges_inr + charges).quantize(Decimal("0.01"))

            order = PaperOrder(
                paper_account_id=acc.id,
                basket_id=basket_id,
                leg_index=idx,
                exchange=inst.exchange,
                holding_mode=normalized_holding,
                trading_symbol=inst.trading_symbol,
                symbol_token=inst.token,
                expiry_date=inst.expiry_date,
                side=side,
                order_type="MARKET",
                quantity=qty,
                filled_quantity=qty,
                average_fill_price=fill_px,
                status="FILLED",
                metadata_payload={
                    "strategy_code": strategy_code,
                    "basket_id": str(basket_id),
                    "holding_mode": normalized_holding,
                },
            )
            db.add(order)
            await db.flush()
            db.add(
                PaperExecution(
                    paper_order_id=order.id,
                    trading_symbol=inst.trading_symbol,
                    side=side,
                    quantity=qty,
                    fill_price=fill_px,
                    slippage_points=slip_pts,
                    charges_inr=charges,
                    executed_at=utc_now(),
                )
            )
            pos = PaperPosition(
                paper_account_id=acc.id,
                basket_id=basket_id,
                underlying_name=inst.underlying_name,
                strategy_code=strategy_code,
                exchange=inst.exchange,
                holding_mode=normalized_holding,
                trading_symbol=inst.trading_symbol,
                symbol_token=inst.token,
                expiry_date=inst.expiry_date,
                side=side,
                quantity=qty,
                initial_quantity=qty,
                lot_size=inst.lot_size,
                average_entry_price=fill_px,
                current_price=fill_px,
                initial_stop_loss_price=init_b_sl_abs if idx == 0 else None,
                highest_favorable_price=Decimal("0.00") if idx == 0 else fill_px,
                basket_stop_loss_inr=resolved_b_sl,
                basket_target_inr=resolved_b_tgt,
                reserved_margin_inr=total_margin_reserved if idx == 0 else Decimal("0.00"),
                status="OPEN",
            )
            db.add(pos)
            leg_summaries.append(
                {
                    "trading_symbol": inst.trading_symbol,
                    "side": side,
                    "quantity": qty,
                    "fill_price": str(fill_px),
                }
            )

        await record_audit_log(
            db,
            action="PAPER_BASKET_SUBMITTED",
            resource_type="paper_basket",
            actor_user_id=user_id,
            resource_id=str(basket_id),
            details={"strategy_code": strategy_code, "legs": leg_summaries},
        )
        await db.commit()
        return {
            "basket_id": str(basket_id),
            "strategy_code": strategy_code,
            "lots": exec_lots,
            "reserved_margin_inr": str(total_margin_reserved),
            "legs": leg_summaries,
            "provenance": "PAPER",
        }

    async def exit_basket(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        basket_id: uuid.UUID,
        exit_reason: str = "MANUAL_BASKET_EXIT",
    ) -> dict[str, Any]:
        acc = await self.get_or_create_account(db, user_id)
        legs = (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.basket_id == basket_id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
        if not legs:
            raise NotFoundError("PaperBasket", str(basket_id))

        # Close short legs first, then protective wings; record daily risk once on net basket P&L
        ordered = sorted(legs, key=lambda p: 0 if p.side.upper() == "SELL" else 1)
        total_net = Decimal("0.00")
        closed_legs = []
        for pos in ordered:
            res = await self.exit_position(
                db,
                user_id=user_id,
                position_id=pos.id,
                exit_reason=exit_reason,
                update_daily_risk=False,
            )
            total_net += Decimal(res["net_pnl_inr"])
            closed_legs.append(res)
        profile = await get_or_create_risk_profile(db, user_id)
        await self._update_daily_risk_after_close(
            db,
            user_id=user_id,
            profile=profile,
            realized_delta=total_net.quantize(Decimal("0.01")),
            basket_id=basket_id,
        )
        await db.commit()
        return {
            "basket_id": str(basket_id),
            "closed_legs": len(closed_legs),
            "net_pnl_inr": str(total_net.quantize(Decimal("0.01"))),
            "exit_reason": exit_reason,
        }

    async def partial_exit_position(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        position_id: uuid.UUID,
        exit_fraction: Decimal = Decimal("0.50"),
        exit_reason: str = "PARTIAL_SCALE_OUT",
    ) -> dict[str, Any]:
        """Close a whole-lot fraction (e.g., 50% at +1R) and lock remaining runner SL at breakeven."""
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

        lot_sz = max(1, pos.lot_size)
        total_lots = max(1, pos.quantity // lot_sz)
        if total_lots < 2:
            raise SafetyViolationError(
                "Partial scale-out requires at least 2 open lots",
                code="PARTIAL_EXIT_INELIGIBLE",
            )

        frac = min(Decimal("0.90"), max(Decimal("0.10"), exit_fraction))
        exit_lots = max(1, min(total_lots - 1, math.floor(total_lots * float(frac))))
        exit_qty = exit_lots * lot_sz
        rem_qty = pos.quantity - exit_qty

        exchange = pos.exchange or "NFO"
        quote = await self.broker.get_quote(exchange, pos.symbol_token, pos.trading_symbol)
        base_px = (quote.bid_price or quote.ltp) if pos.side.upper() == "BUY" else (quote.ask_price or quote.ltp)
        slip_pts = (base_px * (self.slippage_bps / Decimal("10000"))).quantize(Decimal("0.05"))
        slip_pts = round_to_tick(base_px * (self.slippage_bps / Decimal("10000")))
        exit_px = max(Decimal("0.05"), base_px - slip_pts) if pos.side.upper() == "BUY" else (base_px + slip_pts)

        entry_charges = calculate_option_trade_charges(
            side=pos.side,
            price=pos.average_entry_price,
            quantity=exit_qty,
        ).total_charges_inr
        exit_charges = calculate_option_trade_charges(
            side="SELL" if pos.side.upper() == "BUY" else "BUY",
            price=exit_px,
            quantity=exit_qty,
        ).total_charges_inr
        gross_pnl = (
            (exit_px - pos.average_entry_price) * Decimal(exit_qty)
            if pos.side.upper() == "BUY"
            else (pos.average_entry_price - exit_px) * Decimal(exit_qty)
        )
        cash_delta = (gross_pnl - exit_charges).quantize(Decimal("0.01"))
        total_charges = (entry_charges + exit_charges).quantize(Decimal("0.01"))
        net_pnl = (gross_pnl - total_charges).quantize(Decimal("0.01"))

        margin_rel = (
            (pos.reserved_margin_inr * Decimal(exit_qty) / Decimal(pos.quantity)).quantize(Decimal("0.01"))
            if pos.reserved_margin_inr > Decimal("0")
            else (pos.average_entry_price * Decimal(exit_qty)).quantize(Decimal("0.01"))
        )
        acc.reserved_margin_inr = max(Decimal("0.00"), acc.reserved_margin_inr - margin_rel)
        acc.cash_balance_inr = (acc.cash_balance_inr + cash_delta).quantize(Decimal("0.01"))
        acc.realized_pnl_inr = (acc.realized_pnl_inr + net_pnl).quantize(Decimal("0.01"))
        acc.total_charges_inr = (acc.total_charges_inr + exit_charges).quantize(Decimal("0.01"))

        if pos.initial_quantity is None:
            pos.initial_quantity = pos.quantity
        pos.quantity = rem_qty
        pos.reserved_margin_inr = max(Decimal("0.00"), pos.reserved_margin_inr - margin_rel)
        pos.realized_pnl_inr = (pos.realized_pnl_inr + net_pnl).quantize(Decimal("0.01"))
        pos.current_price = exit_px
        pos.unrealized_pnl_inr = self.compute_position_mtm(
            side=pos.side,
            quantity=rem_qty,
            average_entry_price=pos.average_entry_price,
            current_price=exit_px,
        )
        pos.partial_exit_taken = True
        pos.stop_loss_price = pos.average_entry_price
        pos.breakeven_triggered = True

        db.add(
            PaperPositionEvent(
                paper_position_id=pos.id,
                event_type=exit_reason,
                trigger_price=exit_px,
                pnl_inr=net_pnl,
                details=(
                    f"Scaled out {exit_qty} qty @ ₹{exit_px} (charges ₹{total_charges}); "
                    f"{rem_qty} qty runner trailed to breakeven ₹{pos.average_entry_price}"
                ),
            )
        )
        resolved_underlying = pos.underlying_name or pos.trading_symbol[:5]
        market_regime = await _resolve_latest_regime(db, resolved_underlying)
        outcome = "WIN" if net_pnl > Decimal("0") else ("LOSS" if net_pnl < Decimal("0") else "BREAKEVEN")
        await record_journal_entry(
            db,
            user_id=user_id,
            execution_mode="PAPER",
            underlying_name=resolved_underlying,
            trading_symbol=pos.trading_symbol,
            strategy_code=pos.strategy_code or "PAPER_EXECUTION",
            market_regime=market_regime,
            outcome_status=outcome,
            net_pnl_inr=net_pnl,
            charges_inr=total_charges,
            entry_ts=pos.opened_at,
            exit_ts=utc_now(),
            notes=f"{exit_reason}:{exit_qty}/{rem_qty}",
        )
        await self._update_daily_risk_after_close(
            db, user_id=user_id, profile=profile, realized_delta=net_pnl, basket_id=pos.basket_id
        )
        await record_audit_log(
            db,
            action="PAPER_PARTIAL_SCALE_OUT",
            resource_type="paper_position",
            actor_user_id=user_id,
            resource_id=str(pos.id),
            details={"exited_qty": exit_qty, "remaining_qty": rem_qty, "net_pnl_inr": str(net_pnl)},
        )
        await db.commit()
        return {
            "position_id": str(pos.id),
            "exited_quantity": exit_qty,
            "remaining_quantity": rem_qty,
            "exit_price": str(exit_px),
            "cash_delta_inr": str(cash_delta),
            "net_pnl_inr": str(net_pnl),
            "new_stop_loss_price": str(pos.stop_loss_price),
            "partial_exit_taken": True,
        }

    async def _try_condor_adjustment(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        basket_id: uuid.UUID,
        legs: list[PaperPosition],
        legs_meta: list[dict[str, Any]],
        spot: Decimal | None,
    ) -> bool:
        """Evaluate + execute a condor untested-side roll as an alternative to plain exit."""
        from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
        from app.strategies.adjustment import build_untested_roll_candidate, evaluate_condor_adjustment

        if spot is None or len(legs) != 4:
            return False
        basket_orders = (await db.scalars(select(PaperOrder).where(PaperOrder.basket_id == basket_id))).all()
        prior_rolls = [o for o in basket_orders if bool((o.metadata_payload or {}).get("roll"))]
        original_credit = compute_basket_net_credit_inr(legs_meta)
        payoff_legs = [
            OptionLegSpec(
                option_type=str(m.get("option_type") or ""),
                side=str(m.get("side") or ""),
                strike=Decimal(str(m.get("strike_price") or "0")),
                premium=Decimal(str(m.get("entry_price") or "0")),
                quantity=int(m.get("quantity") or 0),
            )
            for m in legs_meta
        ]
        summary = analyze_strategy_payoff(payoff_legs)
        if summary.max_loss_inr is None:
            return False
        shorts = {str(m.get("option_type")): m for m in legs_meta if str(m.get("side")).upper() == "SELL"}
        longs = {str(m.get("option_type")): m for m in legs_meta if str(m.get("side")).upper() == "BUY"}
        if set(shorts) != {"CE", "PE"} or set(longs) != {"CE", "PE"}:
            return False
        ce_k = Decimal(str(shorts["CE"].get("strike_price") or "0"))
        pe_k = Decimal(str(shorts["PE"].get("strike_price") or "0"))
        untested = "PE" if abs(spot - ce_k) <= abs(spot - pe_k) else "CE"
        head = legs[0]
        candidate = await build_untested_roll_candidate(
            db,
            self.broker,
            underlying_name=(head.underlying_name or "NIFTY"),
            expiry_date=head.expiry_date,
            untested_side=untested,
            old_short_strike=Decimal(str(shorts[untested].get("strike_price") or "0")),
            old_long_strike=Decimal(str(longs[untested].get("strike_price") or "0")),
        )
        decision = evaluate_condor_adjustment(
            legs_meta=legs_meta,
            spot_price=spot,
            original_credit_inr=original_credit,
            original_max_loss_inr=summary.max_loss_inr,
            roll_candidate=candidate,
            already_rolled=len(prior_rolls) > 0,
        )
        if not decision.should_roll:
            return False
        try:
            await self.roll_untested_wing(db, user_id=user_id, basket_id=basket_id)
        except SafetyViolationError:
            return False
        return True

    async def roll_untested_wing(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        basket_id: uuid.UUID,
        shift_steps: int = 1,
    ) -> dict[str, Any]:
        """Roll the profitable untested spread inside a 4-leg condor/strangle closer to spot."""
        acc = await self.get_or_create_account(db, user_id)
        profile = await get_or_create_risk_profile(db, user_id)
        legs = list(
            (
                await db.scalars(
                    select(PaperPosition).where(
                        PaperPosition.paper_account_id == acc.id,
                        PaperPosition.basket_id == basket_id,
                        PaperPosition.status == "OPEN",
                    )
                )
            ).all()
        )
        if len(legs) != 4:
            raise SafetyViolationError(
                "Wing rolling requires an open 4-leg defined-risk basket",
                code="ROLL_REQUIRES_4LEG_BASKET",
            )

        leg_meta: list[tuple[PaperPosition, Instrument]] = []
        for pos in legs:
            inst = await self.market_svc.get_instrument(db, pos.trading_symbol)
            leg_meta.append((pos, inst))

        u_name = (leg_meta[0][1].underlying_name or "NIFTY").upper()
        exp_dt = leg_meta[0][1].expiry_date
        if exp_dt is None:
            raise SafetyViolationError("Basket missing option expiry date", code="MISSING_EXPIRY")

        spot_inst = await self.market_svc.get_instrument(db, u_name)
        spot_q = await self.broker.get_quote(spot_inst.exchange, spot_inst.token, spot_inst.trading_symbol)
        spot_px = spot_q.ltp

        ce_short = next((item for item in leg_meta if item[1].option_type == "CE" and item[0].side == "SELL"), None)
        ce_long = next((item for item in leg_meta if item[1].option_type == "CE" and item[0].side == "BUY"), None)
        pe_short = next((item for item in leg_meta if item[1].option_type == "PE" and item[0].side == "SELL"), None)
        pe_long = next((item for item in leg_meta if item[1].option_type == "PE" and item[0].side == "BUY"), None)
        if not (ce_short and ce_long and pe_short and pe_long):
            raise SafetyViolationError(
                "Basket must have short & long legs on both CE and PE sides",
                code="INVALID_CONDOR_STRUCTURE",
            )

        ce_k = ce_short[1].strike_price or Decimal("0")
        pe_k = pe_short[1].strike_price or Decimal("0")
        tested_side = "CE" if abs(spot_px - ce_k) <= abs(spot_px - pe_k) else "PE"
        untested_opt = "PE" if tested_side == "CE" else "CE"
        old_short_pos, old_short_inst = pe_short if untested_opt == "PE" else ce_short
        old_long_pos, old_long_inst = pe_long if untested_opt == "PE" else ce_long
        opposite_short_k = ce_k if untested_opt == "PE" else pe_k

        chain_insts = list(
            (
                await db.scalars(
                    select(Instrument)
                    .where(
                        Instrument.underlying_name == u_name,
                        Instrument.expiry_date == exp_dt,
                        Instrument.option_type == untested_opt,
                        Instrument.is_active.is_(True),
                        Instrument.strike_price.is_not(None),
                    )
                    .order_by(Instrument.strike_price.asc())
                )
            ).all()
        )
        strikes = [i for i in chain_insts if i.strike_price is not None]
        short_idx = next((idx for idx, row in enumerate(strikes) if row.id == old_short_inst.id), None)
        long_idx = next((idx for idx, row in enumerate(strikes) if row.id == old_long_inst.id), None)
        if short_idx is None or long_idx is None:
            raise SafetyViolationError("Could not locate option strike ladder for roll", code="STRIKE_LADDER_MISSING")

        step = max(1, min(2, shift_steps))
        direction = 1 if untested_opt == "PE" else -1
        new_short_idx = short_idx + (direction * step)
        new_long_idx = long_idx + (direction * step)
        if not (0 <= new_short_idx < len(strikes) and 0 <= new_long_idx < len(strikes)):
            raise SafetyViolationError("No inner strikes left to roll wing safely", code="ROLL_BOUND_REACHED")

        new_short_inst = strikes[new_short_idx]
        new_long_inst = strikes[new_long_idx]
        if untested_opt == "PE" and (new_short_inst.strike_price or Decimal("0")) >= opposite_short_k:
            raise SafetyViolationError("Cannot roll PE short across CE short strike", code="ROLL_WOULD_INVERT")
        if untested_opt == "CE" and (new_short_inst.strike_price or Decimal("0")) <= opposite_short_k:
            raise SafetyViolationError("Cannot roll CE short across PE short strike", code="ROLL_WOULD_INVERT")

        # Close existing untested spread (preserving basket_id margin continuity safely)
        # Preserve basket margin allocation on remaining/new wing legs before closing the rolled spread
        roll_margin_pool = (old_short_pos.reserved_margin_inr + old_long_pos.reserved_margin_inr).quantize(
            Decimal("0.01")
        )
        old_short_pos.reserved_margin_inr = Decimal("0.00")
        old_long_pos.reserved_margin_inr = Decimal("0.00")

        close_short = await self.exit_position(
            db, user_id=user_id, position_id=old_short_pos.id, exit_reason="WING_ROLL_CLOSE", update_daily_risk=False
        )
        close_long = await self.exit_position(
            db, user_id=user_id, position_id=old_long_pos.id, exit_reason="WING_ROLL_CLOSE", update_daily_risk=False
        )
        roll_realized = (Decimal(close_short["net_pnl_inr"]) + Decimal(close_long["net_pnl_inr"])).quantize(
            Decimal("0.01")
        )
        await self._update_daily_risk_after_close(
            db, user_id=user_id, profile=profile, realized_delta=roll_realized, basket_id=old_short_pos.basket_id
        )

        qty = old_short_pos.quantity
        new_legs_created: list[dict[str, Any]] = []
        for idx, (inst_row, side) in enumerate(((new_long_inst, "BUY"), (new_short_inst, "SELL"))):
            q = await self.broker.get_quote(inst_row.exchange, inst_row.token, inst_row.trading_symbol)
            base_px = (q.ask_price or q.ltp) if side == "BUY" else (q.bid_price or q.ltp)
            slip = (base_px * (self.slippage_bps / Decimal("10000"))).quantize(Decimal("0.05"))
            slip = round_to_tick(base_px * (self.slippage_bps / Decimal("10000")))
            fill_px = (base_px + slip) if side == "BUY" else max(Decimal("0.05"), base_px - slip)
            charges = calculate_option_trade_charges(side=side, price=fill_px, quantity=qty).total_charges_inr
            acc.cash_balance_inr = (acc.cash_balance_inr - charges).quantize(Decimal("0.01"))
            acc.total_charges_inr = (acc.total_charges_inr + charges).quantize(Decimal("0.01"))
            order = PaperOrder(
                paper_account_id=acc.id,
                basket_id=basket_id,
                leg_index=4 + idx,
                exchange=inst_row.exchange,
                holding_mode=old_short_pos.holding_mode,
                trading_symbol=inst_row.trading_symbol,
                symbol_token=inst_row.token,
                expiry_date=inst_row.expiry_date,
                side=side,
                order_type="MARKET",
                quantity=qty,
                filled_quantity=qty,
                average_fill_price=fill_px,
                status="FILLED",
                metadata_payload={"strategy_code": old_short_pos.strategy_code, "roll": True},
            )
            db.add(order)
            await db.flush()
            db.add(
                PaperExecution(
                    paper_order_id=order.id,
                    trading_symbol=inst_row.trading_symbol,
                    side=side,
                    quantity=qty,
                    fill_price=fill_px,
                    slippage_points=slip,
                    charges_inr=charges,
                    executed_at=utc_now(),
                )
            )
            new_pos = PaperPosition(
                paper_account_id=acc.id,
                basket_id=basket_id,
                underlying_name=inst_row.underlying_name,
                strategy_code=old_short_pos.strategy_code,
                exchange=inst_row.exchange,
                holding_mode=old_short_pos.holding_mode,
                trading_symbol=inst_row.trading_symbol,
                symbol_token=inst_row.token,
                expiry_date=inst_row.expiry_date,
                side=side,
                quantity=qty,
                initial_quantity=qty,
                lot_size=inst_row.lot_size,
                average_entry_price=fill_px,
                current_price=fill_px,
                highest_favorable_price=fill_px,
                basket_stop_loss_inr=old_short_pos.basket_stop_loss_inr,
                basket_target_inr=old_short_pos.basket_target_inr,
                reserved_margin_inr=roll_margin_pool if idx == 0 else Decimal("0.00"),
                adjustment_count=old_short_pos.adjustment_count + 1,
                status="OPEN",
            )
            db.add(new_pos)
            new_legs_created.append(
                {
                    "trading_symbol": inst_row.trading_symbol,
                    "side": side,
                    "strike_price": str(inst_row.strike_price),
                    "fill_price": str(fill_px),
                }
            )

        for rem_pos in (ce_short[0], ce_long[0]) if untested_opt == "PE" else (pe_short[0], pe_long[0]):
            rem_pos.adjustment_count += 1

        await record_audit_log(
            db,
            action="PAPER_WING_ROLLED",
            resource_type="paper_basket",
            actor_user_id=user_id,
            resource_id=str(basket_id),
            details={"untested_side": untested_opt, "new_legs": new_legs_created, "realized_inr": str(roll_realized)},
        )
        await db.commit()
        return {
            "basket_id": str(basket_id),
            "rolled_side": untested_opt,
            "old_short_strike": str(old_short_inst.strike_price),
            "new_short_strike": str(new_short_inst.strike_price),
            "new_long_strike": str(new_long_inst.strike_price),
            "net_roll_realized_inr": str(roll_realized),
            "adjustment_count": old_short_pos.adjustment_count + 1,
            "new_legs": new_legs_created,
        }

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

        profile = await get_or_create_risk_profile(db, user_id)
        cap = (
            profile.capital_inr.quantize(Decimal("0.01"))
            if profile.capital_inr > Decimal("0")
            else settings.initial_capital_inr.quantize(Decimal("0.01"))
        )
        acc.initial_capital_inr = cap
        acc.cash_balance_inr = cap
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
        return {"status": "reset", "cash_balance_inr": str(acc.cash_balance_inr.quantize(Decimal("0.01")))}
