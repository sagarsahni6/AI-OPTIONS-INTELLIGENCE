"""Service layer for AI Equity Delivery (CNC): DB persistence, Risk checks, Live/Paper Execution & Trailing Monitor."""

from __future__ import annotations

import contextlib
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter, BrokerOrderRequest, BrokerQuote
from app.core.config import TradingMode, get_settings
from app.core.exceptions import AuthorizationError, ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.equity_delivery.ensemble import DeliveryHorizon
from app.equity_delivery.risk_manager import DeliveryRiskManager
from app.equity_delivery.scanner import EquityDeliveryScanner
from app.market_data.ingestion.service import MarketDataService
from app.models.equity_delivery import DeliveryPosition, DeliverySignal
from app.models.market import Instrument
from app.models.trading import BrokerOrder
from app.notifications.service import NotificationService, NotificationType
from app.risk.kill_switch import get_or_create_risk_profile

logger = get_logger(__name__)


def _dec(val: float | int | str | Decimal, places: str = "0.01") -> Decimal:
    return Decimal(str(val)).quantize(Decimal(places))


def serialize_signal(sig: DeliverySignal) -> dict[str, Any]:
    return {
        "id": str(sig.id),
        "symbol": sig.symbol,
        "trading_symbol": sig.trading_symbol or f"{sig.symbol}-EQ",
        "exchange": sig.exchange,
        "symbol_token": sig.symbol_token,
        "sector": sig.sector,
        "horizon": sig.horizon,
        "ai_score": float(sig.ai_score),
        "conviction": sig.conviction,
        "data_provenance": sig.data_provenance,
        "factor_breakdown": sig.factor_breakdown or {},
        "ai_thesis": sig.ai_thesis or {},
        "entry_price": float(sig.entry_price),
        "stop_loss": float(sig.stop_loss),
        "target_1": float(sig.target_1),
        "target_2": float(sig.target_2),
        "atr_14": float(sig.atr_14),
        "suggested_qty": sig.suggested_qty,
        "max_risk_amount": float(sig.max_risk_inr),
        "reward_risk_t1": float(sig.reward_risk_t1),
        "reward_risk_t2": float(sig.reward_risk_t2),
        "status": sig.status,
        "rationale": sig.rationale,
        "created_at": sig.created_at.isoformat() if sig.created_at else None,
    }


def serialize_position(pos: DeliveryPosition) -> dict[str, Any]:
    return {
        "id": str(pos.id),
        "signal_id": str(pos.signal_id) if pos.signal_id else None,
        "symbol": pos.symbol,
        "trading_symbol": pos.trading_symbol or f"{pos.symbol}-EQ",
        "exchange": pos.exchange,
        "symbol_token": pos.symbol_token,
        "sector": pos.sector,
        "horizon": pos.horizon,
        "mode": pos.mode,
        "product_type": pos.product_type,
        "initial_qty": pos.initial_qty,
        "qty": pos.qty,
        "avg_price": float(pos.avg_price),
        "current_price": float(pos.current_price),
        "highest_price": float(pos.highest_price),
        "atr_14": float(pos.atr_14),
        "initial_stop_loss": float(pos.initial_stop_loss),
        "stop_loss": float(pos.stop_loss),
        "trailing_sl": float(pos.trailing_sl),
        "target_1": float(pos.target_1),
        "target_2": float(pos.target_2),
        "t1_hit": pos.t1_hit,
        "unrealized_pnl": float(pos.unrealized_pnl),
        "realized_pnl": float(pos.realized_pnl),
        "broker_order_id": pos.broker_order_id,
        "exit_order_id": pos.exit_order_id,
        "exit_reason": pos.exit_reason,
        "status": pos.status,
        "created_at": pos.created_at.isoformat() if pos.created_at else None,
        "closed_at": pos.closed_at.isoformat() if pos.closed_at else None,
    }


class EquityDeliveryService:
    """Coordinates scanning, risk validation, CNC order placement, and trailing SL monitoring."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.broker = broker
        self.market_svc = MarketDataService(broker)
        self.notifier = NotificationService()

    async def scan_and_persist(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        custom_watchlist: list[str] | None = None,
        sector_filter: str | None = None,
        min_score: float = 62.0,
        limit: int = 15,
        capital_inr: float = 500_000.0,
        use_nim_ai: bool = True,
    ) -> list[dict[str, Any]]:
        risk_mgr = DeliveryRiskManager(total_delivery_capital=capital_inr)
        scanner = EquityDeliveryScanner(risk_manager=risk_mgr)

        results = await scanner.scan_live(
            db,
            self.broker,
            horizon=horizon,
            custom_watchlist=custom_watchlist,
            sector_filter=sector_filter,
            min_score=min_score,
            limit=limit,
            use_nim_ai=use_nim_ai,
        )

        # Expire older PENDING signals for this user & horizon so the queue stays fresh
        old_pending = (
            await db.scalars(
                select(DeliverySignal).where(
                    DeliverySignal.user_id == user_id,
                    DeliverySignal.horizon == horizon.value,
                    DeliverySignal.status == "PENDING",
                )
            )
        ).all()
        for old in old_pending:
            old.status = "EXPIRED"

        created_rows: list[DeliverySignal] = []
        for res in results:
            row = DeliverySignal(
                user_id=user_id,
                symbol=res.score.symbol,
                trading_symbol=res.trading_symbol or f"{res.score.symbol}-EQ",
                exchange=res.exchange,
                symbol_token=res.symbol_token,
                sector=res.score.sector,
                horizon=res.score.horizon.value,
                ai_score=_dec(res.score.ai_score, "0.01"),
                conviction=res.score.conviction,
                data_provenance=res.data_provenance,
                factor_breakdown=res.score.factors.to_dict(),
                ai_thesis=res.score.ai_thesis,
                entry_price=_dec(res.risk_plan.entry_price),
                stop_loss=_dec(res.risk_plan.stop_loss),
                target_1=_dec(res.risk_plan.target_1),
                target_2=_dec(res.risk_plan.target_2),
                atr_14=_dec(res.risk_plan.atr_14),
                suggested_qty=res.risk_plan.suggested_qty,
                max_risk_inr=_dec(res.risk_plan.max_risk_amount),
                reward_risk_t1=_dec(res.risk_plan.reward_risk_t1, "0.01"),
                reward_risk_t2=_dec(res.risk_plan.reward_risk_t2, "0.01"),
                status="PENDING",
                rationale=res.score.rationale,
            )
            db.add(row)
            created_rows.append(row)

        await db.flush()

        for row in created_rows[:3]:
            if float(row.ai_score) >= 75.0:
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.NEW_OPPORTUNITY,
                    severity="INFO",
                    title=f"Delivery {row.horizon}: {row.symbol}",
                    message=(
                        f"AI Score {float(row.ai_score):.1f}/100 · Entry ₹{row.entry_price} · "
                        f"SL ₹{row.stop_loss} · T1 ₹{row.target_1} / T2 ₹{row.target_2}"
                    ),
                    dedup_key=f"delivery-scan-{row.id}",
                    payload={"symbol": row.symbol, "horizon": row.horizon, "signal_id": str(row.id)},
                )

        await db.commit()
        return [serialize_signal(r) for r in created_rows]

    async def analyze_symbol_with_agents(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        symbol: str,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        capital_inr: float = 500_000.0,
        use_nim_ai: bool = True,
        refresh_sentiment: bool = False,
    ) -> dict[str, Any]:
        """Run all 7 specialized Equity Delivery AI Agents on any symbol and persist a signal."""
        risk_mgr = DeliveryRiskManager(total_delivery_capital=capital_inr)
        scanner = EquityDeliveryScanner(risk_manager=risk_mgr)
        res = await scanner.analyze_single_symbol(
            db,
            self.broker,
            symbol=symbol,
            horizon=horizon,
            use_nim_ai=use_nim_ai,
            refresh_sentiment=refresh_sentiment,
        )
        # Expire older PENDING signals for this same symbol + horizon
        old_rows = (
            await db.scalars(
                select(DeliverySignal).where(
                    DeliverySignal.user_id == user_id,
                    DeliverySignal.symbol == res.score.symbol,
                    DeliverySignal.horizon == horizon.value,
                    DeliverySignal.status == "PENDING",
                )
            )
        ).all()
        for old in old_rows:
            old.status = "EXPIRED"

        row = DeliverySignal(
            user_id=user_id,
            symbol=res.score.symbol,
            trading_symbol=res.trading_symbol or f"{res.score.symbol}-EQ",
            exchange=res.exchange,
            symbol_token=res.symbol_token,
            sector=res.score.sector,
            horizon=res.score.horizon.value,
            ai_score=_dec(res.score.ai_score, "0.01"),
            conviction=res.score.conviction,
            data_provenance=res.data_provenance,
            factor_breakdown=res.score.factors.to_dict(),
            ai_thesis=res.score.ai_thesis,
            entry_price=_dec(res.risk_plan.entry_price),
            stop_loss=_dec(res.risk_plan.stop_loss),
            target_1=_dec(res.risk_plan.target_1),
            target_2=_dec(res.risk_plan.target_2),
            atr_14=_dec(res.risk_plan.atr_14),
            suggested_qty=res.risk_plan.suggested_qty,
            max_risk_inr=_dec(res.risk_plan.max_risk_amount),
            reward_risk_t1=_dec(res.risk_plan.reward_risk_t1, "0.01"),
            reward_risk_t2=_dec(res.risk_plan.reward_risk_t2, "0.01"),
            status="PENDING",
            rationale=res.score.rationale,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        item = serialize_signal(row)
        live_quotes = await self._resolve_live_quotes_for_symbols(db, [row.symbol])
        q = live_quotes.get(row.symbol.upper())
        item["live_ltp"] = float(q.ltp) if (q is not None and q.ltp > Decimal("0")) else float(row.entry_price)
        return item

    async def _resolve_live_quotes_for_symbols(
        self,
        db: AsyncSession,
        symbols: list[str],
    ) -> dict[str, BrokerQuote]:
        """Resolve fresh quotes via SmartWebSocketV2 cache or batch broker quote, subscribing live tokens."""
        clean = sorted({s.strip().upper().removesuffix("-EQ") for s in symbols if s})
        if not clean:
            return {}
        t_syms = [f"{s}-EQ" for s in clean]
        insts = list(
            (
                await db.scalars(
                    select(Instrument).where(
                        Instrument.is_active.is_(True),
                        Instrument.instrument_type == "EQ",
                        (
                            func.upper(Instrument.underlying_name).in_(clean)
                            | func.upper(Instrument.trading_symbol).in_(t_syms)
                        ),
                    )
                )
            ).all()
        )
        if not insts:
            return {}
        if getattr(self.broker, "adapter_name", "mock") == "angel_one":
            from app.market_data.ingestion.streamer import live_streamer

            await live_streamer.ensure_instruments_subscribed(insts)
        quotes_map: dict[tuple[str, str], BrokerQuote] = {}
        with contextlib.suppress(Exception):
            quotes_map = await self.market_svc._fetch_quotes_map(insts)
        by_sym: dict[str, BrokerQuote] = {}
        for inst in insts:
            q = quotes_map.get((inst.exchange, inst.token))
            if q is not None and q.ltp > Decimal("0"):
                by_sym[inst.underlying_name.upper()] = q
        return by_sym

    async def list_signals(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        horizon: DeliveryHorizon | None = None,
        sector: str | None = None,
        min_score: float = 0.0,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        stmt = select(DeliverySignal).where(DeliverySignal.user_id == user_id)
        if horizon is not None:
            stmt = stmt.where(DeliverySignal.horizon == horizon.value)
        if sector:
            stmt = stmt.where(DeliverySignal.sector == sector)
        if status:
            stmt = stmt.where(DeliverySignal.status == status.upper())
        else:
            stmt = stmt.where(DeliverySignal.status != "EXPIRED")
        stmt = stmt.order_by(desc(DeliverySignal.ai_score), desc(DeliverySignal.created_at)).limit(100)
        rows = [r for r in (await db.scalars(stmt)).all() if float(r.ai_score) >= min_score]
        live_quotes = await self._resolve_live_quotes_for_symbols(db, [r.symbol for r in rows])

        out: list[dict[str, Any]] = []
        for r in rows:
            item = serialize_signal(r)
            q = live_quotes.get(r.symbol.upper())
            if q is not None and q.ltp > Decimal("0"):
                item["live_ltp"] = float(q.ltp)
                if q.prev_close and q.prev_close > Decimal("0"):
                    item["live_change_pct"] = round(float((q.ltp - q.prev_close) / q.prev_close * Decimal("100")), 2)
                else:
                    item["live_change_pct"] = None
            else:
                item["live_ltp"] = float(r.entry_price)
                item["live_change_pct"] = None
            out.append(item)
        return out

    async def approve_signal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        signal_id: uuid.UUID,
        mode: str = "PAPER",
        qty_override: int | None = None,
    ) -> dict[str, Any]:
        sig = await db.scalar(
            select(DeliverySignal).where(DeliverySignal.id == signal_id, DeliverySignal.user_id == user_id)
        )
        if sig is None:
            raise NotFoundError("DeliverySignal", str(signal_id))
        if sig.status != "PENDING":
            raise ConflictError(f"Delivery signal already {sig.status}")

        profile = await get_or_create_risk_profile(db, user_id)
        if profile.kill_switch_active:
            raise AuthorizationError("Global kill switch is active — new Equity Delivery orders are blocked")

        open_count = len(
            (
                await db.scalars(
                    select(DeliveryPosition.id).where(
                        DeliveryPosition.user_id == user_id,
                        DeliveryPosition.status == "OPEN",
                    )
                )
            ).all()
        )
        if open_count >= max(profile.max_simultaneous_positions, 12):
            raise ValidationError("Maximum open Equity Delivery positions reached")

        qty = int(qty_override or sig.suggested_qty)
        if qty < 1:
            raise ValidationError("Order quantity must be >= 1")

        norm_mode = mode.upper()
        settings = get_settings()
        if norm_mode == "LIVE":
            if (
                settings.trading_mode != TradingMode.LIVE_APPROVAL_REQUIRED
                or not settings.live_execution_enabled
            ):
                raise AuthorizationError(
                    "Live CNC execution is disabled. Enable LIVE_APPROVAL_REQUIRED & "
                    "live execution in Settings, or use Paper Mode."
                )

        # Resolve NSE EQ instrument & fresh fill price
        trading_symbol = sig.trading_symbol or f"{sig.symbol}-EQ"
        symbol_token = sig.symbol_token
        exchange = sig.exchange or "NSE"
        fill_price = sig.entry_price

        with contextlib.suppress(Exception):
            inst = await self.market_svc.get_instrument(db, sig.symbol)
            trading_symbol = inst.trading_symbol
            symbol_token = inst.token
            exchange = inst.exchange
            quote = await self.broker.get_quote(exchange, symbol_token, trading_symbol)
            if quote.ltp > Decimal("0"):
                fill_price = quote.ltp

        idemp_key = f"del-buy-{sig.id}-{uuid.uuid4().hex[:8]}"
        order_tag = f"DEL_{sig.symbol}"[:20]

        if norm_mode == "LIVE":
            req = BrokerOrderRequest(
                exchange=exchange,
                trading_symbol=trading_symbol,
                symbol_token=symbol_token,
                side="BUY",
                order_type="MARKET",
                product_type="DELIVERY",
                variety="NORMAL",
                duration="DAY",
                quantity=qty,
                price=Decimal("0.00"),
                trigger_price=Decimal("0.00"),
                order_tag=order_tag,
                idempotency_key=idemp_key,
            )
            res = await self.broker.place_order(req)
            broker_order = BrokerOrder(
                user_id=user_id,
                idempotency_key=idemp_key,
                broker_name=getattr(self.broker, "adapter_name", "angel_one"),
                broker_order_id=res.broker_order_id,
                order_tag=order_tag,
                exchange=exchange,
                trading_symbol=trading_symbol,
                symbol_token=symbol_token,
                side="BUY",
                order_type="MARKET",
                product_type="DELIVERY",
                quantity=qty,
                filled_quantity=qty if res.accepted else 0,
                average_fill_price=fill_price if res.accepted else None,
                status=res.status,
                rejection_reason=None if res.accepted else res.message,
                raw_response=res.raw_response,
            )
            db.add(broker_order)
            if not res.accepted:
                await db.commit()
                raise ValidationError(f"Broker rejected CNC order: {res.message}")
            broker_order_id = res.broker_order_id or f"CNC-{uuid.uuid4().hex[:8].upper()}"
        else:
            broker_order_id = f"PAPER-CNC-{uuid.uuid4().hex[:8].upper()}"

        sig.status = "APPROVED"
        pos = DeliveryPosition(
            user_id=user_id,
            signal_id=sig.id,
            symbol=sig.symbol,
            trading_symbol=trading_symbol,
            exchange=exchange,
            symbol_token=symbol_token,
            sector=sig.sector,
            horizon=sig.horizon,
            mode=norm_mode,
            product_type="DELIVERY",
            initial_qty=qty,
            qty=qty,
            avg_price=fill_price,
            current_price=fill_price,
            highest_price=fill_price,
            atr_14=sig.atr_14,
            initial_stop_loss=sig.stop_loss,
            stop_loss=sig.stop_loss,
            trailing_sl=sig.stop_loss,
            target_1=sig.target_1,
            target_2=sig.target_2,
            t1_hit=False,
            unrealized_pnl=Decimal("0.00"),
            realized_pnl=Decimal("0.00"),
            broker_order_id=broker_order_id,
            status="OPEN",
        )
        db.add(pos)
        await db.flush()

        await record_audit_log(
            db,
            actor_user_id=user_id,
            action="EQUITY_DELIVERY_APPROVED",
            resource_type="DeliveryPosition",
            resource_id=str(pos.id),
            details={"symbol": pos.symbol, "mode": norm_mode, "qty": qty, "product_type": "DELIVERY"},
        )
        await self.notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.ORDER_ACCEPTED,
            severity="INFO",
            title=f"CNC Delivery Entry: {pos.symbol}",
            message=f"{norm_mode} BUY {qty} {pos.trading_symbol} @ ₹{fill_price} · SL ₹{pos.stop_loss}",
            dedup_key=f"delivery-entry-{pos.id}",
        )
        await db.commit()
        return serialize_position(pos)

    async def reject_signal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        signal_id: uuid.UUID,
    ) -> dict[str, Any]:
        sig = await db.scalar(
            select(DeliverySignal).where(DeliverySignal.id == signal_id, DeliverySignal.user_id == user_id)
        )
        if sig is None:
            raise NotFoundError("DeliverySignal", str(signal_id))
        sig.status = "REJECTED"
        await db.commit()
        return {"status": "REJECTED", "id": str(sig.id)}

    async def list_positions(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        stmt = select(DeliveryPosition).where(DeliveryPosition.user_id == user_id)
        if status:
            stmt = stmt.where(DeliveryPosition.status == status.upper())
        stmt = stmt.order_by(desc(DeliveryPosition.created_at)).limit(100)
        rows = (await db.scalars(stmt)).all()
        open_syms = [r.symbol for r in rows if r.status == "OPEN"]
        live_quotes = await self._resolve_live_quotes_for_symbols(db, open_syms)
        out: list[dict[str, Any]] = []
        for r in rows:
            item = serialize_position(r)
            if r.status == "OPEN":
                q = live_quotes.get(r.symbol.upper())
                if q is not None and q.ltp > Decimal("0"):
                    item["current_price"] = float(q.ltp)
                    item["unrealized_pnl"] = float(
                        ((q.ltp - r.avg_price) * Decimal(r.qty)).quantize(Decimal("0.01"))
                    )
            out.append(item)
        return out

    async def exit_position(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        position_id: uuid.UUID,
        reason: str = "MANUAL_EXIT",
    ) -> dict[str, Any]:
        pos = await db.scalar(
            select(DeliveryPosition).where(DeliveryPosition.id == position_id, DeliveryPosition.user_id == user_id)
        )
        if pos is None:
            raise NotFoundError("DeliveryPosition", str(position_id))
        if pos.status != "OPEN":
            raise ConflictError("Delivery position already closed")

        exit_price = pos.current_price
        with contextlib.suppress(Exception):
            if pos.symbol_token:
                q = await self.broker.get_quote(pos.exchange, pos.symbol_token, pos.trading_symbol)
                if q.ltp > Decimal("0"):
                    exit_price = q.ltp

        exit_order_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=exit_price)
        pnl_chunk = ((exit_price - pos.avg_price) * Decimal(pos.qty)).quantize(Decimal("0.01"))
        pos.current_price = exit_price
        pos.realized_pnl = (pos.realized_pnl + pnl_chunk).quantize(Decimal("0.01"))
        pos.unrealized_pnl = Decimal("0.00")
        pos.exit_order_id = exit_order_id
        pos.exit_reason = reason
        pos.status = "CLOSED"
        pos.closed_at = utc_now()

        await record_audit_log(
            db,
            actor_user_id=user_id,
            action="EQUITY_DELIVERY_EXIT",
            resource_type="DeliveryPosition",
            resource_id=str(pos.id),
            details={"symbol": pos.symbol, "reason": reason, "realized_pnl": str(pos.realized_pnl)},
        )
        await db.commit()
        return serialize_position(pos)

    async def monitor_open_positions(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
    ) -> dict[str, Any]:
        """Update MTM, process T1 partial booking, ratchet Trailing SL, and exit on SL/T2."""
        positions = (
            await db.scalars(
                select(DeliveryPosition).where(
                    DeliveryPosition.user_id == user_id,
                    DeliveryPosition.status == "OPEN",
                )
            )
        ).all()
        if not positions:
            return {"checked": 0, "updated": 0, "closed": [], "mtm_updates": []}

        updated = 0
        closed: list[dict[str, Any]] = []
        mtm_updates: list[dict[str, Any]] = []
        live_quotes = await self._resolve_live_quotes_for_symbols(db, [p.symbol for p in positions])

        for pos in positions:
            ltp = pos.current_price
            q = live_quotes.get(pos.symbol.upper())
            if q is not None and q.ltp > Decimal("0"):
                ltp = q.ltp
            else:
                with contextlib.suppress(Exception):
                    tok = pos.symbol_token
                    t_sym = pos.trading_symbol or f"{pos.symbol}-EQ"
                    if not tok:
                        inst = await self.market_svc.get_instrument(db, pos.symbol)
                        tok = inst.token
                        t_sym = inst.trading_symbol
                    direct_q = await self.broker.get_quote(pos.exchange, tok, t_sym)
                    if direct_q.ltp > Decimal("0"):
                        ltp = direct_q.ltp

            pos.current_price = ltp
            if ltp > pos.highest_price:
                pos.highest_price = ltp

            # 1. Check stop-loss / trailing SL breach
            if ltp <= pos.trailing_sl:
                reason = "TRAILING_SL_TRIGGERED" if pos.trailing_sl > pos.initial_stop_loss else "STOP_LOSS_TRIGGERED"
                exit_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=ltp)
                pnl_chunk = ((ltp - pos.avg_price) * Decimal(pos.qty)).quantize(Decimal("0.01"))
                pos.realized_pnl = (pos.realized_pnl + pnl_chunk).quantize(Decimal("0.01"))
                pos.unrealized_pnl = Decimal("0.00")
                pos.exit_order_id = exit_id
                pos.exit_reason = reason
                pos.status = "CLOSED"
                pos.closed_at = utc_now()
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.STOP_LOSS_TRIGGERED,
                    severity="WARNING",
                    title=f"Delivery SL Hit: {pos.symbol}",
                    message=f"{pos.symbol} exited @ ₹{ltp} ({reason}). Realized P&L ₹{pos.realized_pnl}",
                    dedup_key=f"delivery-sl-{pos.id}",
                )
                closed.append(serialize_position(pos))
                updated += 1
                continue

            # 2. Check Target 2 full profit exit
            if ltp >= pos.target_2:
                exit_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=ltp)
                pnl_chunk = ((ltp - pos.avg_price) * Decimal(pos.qty)).quantize(Decimal("0.01"))
                pos.realized_pnl = (pos.realized_pnl + pnl_chunk).quantize(Decimal("0.01"))
                pos.unrealized_pnl = Decimal("0.00")
                pos.exit_order_id = exit_id
                pos.exit_reason = "TARGET_2_REACHED"
                pos.status = "CLOSED"
                pos.closed_at = utc_now()
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.TARGET_REACHED,
                    severity="INFO",
                    title=f"Delivery Target 2 Hit: {pos.symbol}",
                    message=f"{pos.symbol} booked full profit @ ₹{ltp}. Realized P&L ₹{pos.realized_pnl}",
                    dedup_key=f"delivery-t2-{pos.id}",
                )
                closed.append(serialize_position(pos))
                updated += 1
                continue

            # 3. Check Target 1 staged 50% booking + breakeven SL lock
            if not pos.t1_hit and ltp >= pos.target_1:
                pos.t1_hit = True
                if pos.qty >= 2:
                    half_qty = pos.qty // 2
                    await self._submit_exit_order(db, pos, qty=half_qty, price=ltp)
                    partial_pnl = ((ltp - pos.avg_price) * Decimal(half_qty)).quantize(Decimal("0.01"))
                    pos.realized_pnl = (pos.realized_pnl + partial_pnl).quantize(Decimal("0.01"))
                    pos.qty = pos.qty - half_qty
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.TARGET_REACHED,
                    severity="INFO",
                    title=f"Delivery T1 Booked: {pos.symbol}",
                    message=f"{pos.symbol} hit T1 ₹{pos.target_1}. Trailing SL moved to breakeven ₹{pos.avg_price}",
                    dedup_key=f"delivery-t1-{pos.id}",
                )

            # 4. Ratchet Trailing SL
            new_sl, _ = DeliveryRiskManager.update_trailing_stop(
                entry_price=float(pos.avg_price),
                current_price=float(ltp),
                current_trailing_sl=float(pos.trailing_sl),
                target_1=float(pos.target_1),
                atr14=float(pos.atr_14),
                horizon=DeliveryHorizon(pos.horizon),
            )
            pos.trailing_sl = _dec(new_sl)
            pos.unrealized_pnl = ((ltp - pos.avg_price) * Decimal(pos.qty)).quantize(Decimal("0.01"))
            mtm_updates.append(
                {
                    "id": str(pos.id),
                    "symbol": pos.symbol,
                    "current_price": float(pos.current_price),
                    "highest_price": float(pos.highest_price),
                    "trailing_sl": float(pos.trailing_sl),
                    "unrealized_pnl": float(pos.unrealized_pnl),
                    "realized_pnl": float(pos.realized_pnl),
                    "t1_hit": pos.t1_hit,
                    "qty": pos.qty,
                }
            )
            updated += 1

        await db.commit()
        return {"checked": len(positions), "updated": updated, "closed": closed, "mtm_updates": mtm_updates}

    async def _submit_exit_order(
        self,
        db: AsyncSession,
        pos: DeliveryPosition,
        *,
        qty: int,
        price: Decimal,
    ) -> str:
        if pos.mode != "LIVE":
            return f"PAPER-SELL-{uuid.uuid4().hex[:8].upper()}"

        idemp_key = f"del-sell-{pos.id}-{uuid.uuid4().hex[:8]}"
        order_tag = f"DEL_X_{pos.symbol}"[:20]
        req = BrokerOrderRequest(
            exchange=pos.exchange or "NSE",
            trading_symbol=pos.trading_symbol or f"{pos.symbol}-EQ",
            symbol_token=pos.symbol_token,
            side="SELL",
            order_type="MARKET",
            product_type="DELIVERY",
            variety="NORMAL",
            duration="DAY",
            quantity=qty,
            price=Decimal("0.00"),
            trigger_price=Decimal("0.00"),
            order_tag=order_tag,
            idempotency_key=idemp_key,
        )
        res = await self.broker.place_order(req)
        db.add(
            BrokerOrder(
                user_id=pos.user_id,
                idempotency_key=idemp_key,
                broker_name=getattr(self.broker, "adapter_name", "angel_one"),
                broker_order_id=res.broker_order_id,
                order_tag=order_tag,
                exchange=pos.exchange or "NSE",
                trading_symbol=pos.trading_symbol or f"{pos.symbol}-EQ",
                symbol_token=pos.symbol_token,
                side="SELL",
                order_type="MARKET",
                product_type="DELIVERY",
                quantity=qty,
                filled_quantity=qty if res.accepted else 0,
                average_fill_price=price if res.accepted else None,
                status=res.status,
                rejection_reason=None if res.accepted else res.message,
                raw_response=res.raw_response,
            )
        )
        if not res.accepted:
            raise ValidationError(f"Broker rejected CNC exit order: {res.message}")
        return res.broker_order_id or f"CNC-SELL-{uuid.uuid4().hex[:8].upper()}"
