from __future__ import annotations

import uuid
from datetime import time
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerAdapter
from app.core.config import get_settings
from app.core.time_utils import to_ist, utc_now
from app.execution.live_exit import submit_live_position_exit
from app.execution.reconciler import reconcile_orders_and_trades
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument
from app.models.trading import Position
from app.notifications.service import NotificationService, NotificationType
from app.websocket.hub import ws_hub


def _round_to_tick(price: Decimal, tick: Decimal = Decimal("0.05")) -> Decimal:
    return ((price / tick).quantize(Decimal("1")) * tick).quantize(Decimal("0.01"))


class LivePositionMonitor:
    """Monitors live broker positions for reconciliation, MTM, trailing SL, +1R breakeven, and EOD square-off."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.broker = broker
        self.market_svc = MarketDataService(broker)
        self.notifier = NotificationService()

    async def monitor_user_positions(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        now_override_utc=None,
    ) -> dict[str, Any]:
        reconcile_summary = await reconcile_orders_and_trades(db, broker=self.broker, user_id=user_id)
        positions = (
            await db.scalars(
                select(Position).where(
                    Position.user_id == user_id,
                    Position.status == "OPEN",
                )
            )
        ).all()
        if not positions:
            return {"reconciled": reconcile_summary, "checked_positions": 0, "exited": []}

        now = now_override_utc or utc_now()
        now_ist = to_ist(now)
        exited: list[dict[str, Any]] = []
        mtm_updates: list[dict[str, Any]] = []

        for pos in positions:
            inst = await db.scalar(select(Instrument).where(Instrument.token == pos.symbol_token))
            exchange = pos.exchange or (inst.exchange if inst else "NFO")
            quote = None
            if inst is not None and getattr(self.broker, "adapter_name", "mock") == "angel_one":
                quote = await self.market_svc._get_cached_live_quote(inst, get_settings().market_data_stale_ms)
            if quote is None:
                quote = await self.broker.get_quote(exchange, pos.symbol_token, pos.trading_symbol)
            ltp = quote.ltp
            pos.current_price = ltp
            is_buy = pos.side.upper() == "BUY"
            pos.unrealized_pnl_inr = (
                (ltp - pos.average_entry_price) * Decimal(pos.quantity)
                if is_buy
                else (pos.average_entry_price - ltp) * Decimal(pos.quantity)
            ).quantize(Decimal("0.01"))

            sl_hit = (is_buy and ltp <= pos.stop_loss_price) or ((not is_buy) and ltp >= pos.stop_loss_price)
            tgt_hit = (
                pos.target_price > Decimal("0")
                and pos.target_price != pos.average_entry_price
                and ((is_buy and ltp >= pos.target_price) or ((not is_buy) and ltp <= pos.target_price))
            )

            # Progressive 4-stage profit lock: +0.55R half-risk, +0.90R BE+charges, >=60%/85% target ratchets
            if not sl_hit and not tgt_hit:
                init_sl = (
                    pos.initial_stop_loss_price
                    if pos.initial_stop_loss_price is not None
                    else pos.stop_loss_price
                )
                charge_pad = max(Decimal("0.05"), _round_to_tick(pos.average_entry_price * Decimal("0.0025")))
                if is_buy:
                    if pos.highest_favorable_price is None or ltp > pos.highest_favorable_price:
                        pos.highest_favorable_price = ltp
                    init_risk = pos.average_entry_price - init_sl
                    if init_risk > Decimal("0"):
                        if ltp >= pos.average_entry_price + (init_risk * Decimal("0.55")):
                            half_sl = max(
                                Decimal("0.05"),
                                _round_to_tick(pos.average_entry_price - (init_risk * Decimal("0.45"))),
                            )
                            if pos.stop_loss_price is None or half_sl > pos.stop_loss_price:
                                pos.stop_loss_price = half_sl
                        if (
                            not pos.breakeven_triggered
                            and ltp >= pos.average_entry_price + (init_risk * Decimal("0.90"))
                        ):
                            be_px = _round_to_tick(pos.average_entry_price + charge_pad)
                            if pos.stop_loss_price is None or be_px > pos.stop_loss_price:
                                pos.stop_loss_price = be_px
                                pos.breakeven_triggered = True
                    if pos.target_price is not None:
                        tgt_dist = abs(pos.target_price - pos.average_entry_price)
                        if tgt_dist > Decimal("0"):
                            if ltp >= pos.average_entry_price + (tgt_dist * Decimal("0.85")):
                                lock_px = _round_to_tick(pos.average_entry_price + (tgt_dist * Decimal("0.65")))
                                if lock_px > pos.stop_loss_price:
                                    pos.stop_loss_price = lock_px
                                    pos.breakeven_triggered = True
                            elif ltp >= pos.average_entry_price + (tgt_dist * Decimal("0.60")):
                                lock_px = _round_to_tick(pos.average_entry_price + (tgt_dist * Decimal("0.35")))
                                if lock_px > pos.stop_loss_price:
                                    pos.stop_loss_price = lock_px
                                    pos.breakeven_triggered = True
                    if (
                        pos.breakeven_triggered
                        and pos.trailing_sl_pct is not None
                        and pos.highest_favorable_price is not None
                    ):
                        trailed = max(
                            Decimal("0.05"),
                            _round_to_tick(
                                pos.highest_favorable_price * (Decimal("1") - pos.trailing_sl_pct / Decimal("100"))
                            ),
                        )
                        if trailed > pos.stop_loss_price:
                            pos.stop_loss_price = trailed
                else:
                    if pos.highest_favorable_price is None or ltp < pos.highest_favorable_price:
                        pos.highest_favorable_price = ltp
                    init_risk = init_sl - pos.average_entry_price
                    if init_risk > Decimal("0"):
                        if ltp <= pos.average_entry_price - (init_risk * Decimal("0.55")):
                            half_sl = _round_to_tick(pos.average_entry_price + (init_risk * Decimal("0.45")))
                            if pos.stop_loss_price is None or half_sl < pos.stop_loss_price:
                                pos.stop_loss_price = half_sl
                        if (
                            not pos.breakeven_triggered
                            and ltp <= pos.average_entry_price - (init_risk * Decimal("0.90"))
                        ):
                            be_px = max(Decimal("0.05"), _round_to_tick(pos.average_entry_price - charge_pad))
                            if pos.stop_loss_price is None or be_px < pos.stop_loss_price:
                                pos.stop_loss_price = be_px
                                pos.breakeven_triggered = True
                    if pos.target_price is not None:
                        tgt_dist = abs(pos.target_price - pos.average_entry_price)
                        if tgt_dist > Decimal("0"):
                            if ltp <= pos.average_entry_price - (tgt_dist * Decimal("0.85")):
                                lock_px = max(
                                    Decimal("0.05"),
                                    _round_to_tick(pos.average_entry_price - (tgt_dist * Decimal("0.65"))),
                                )
                                if lock_px < pos.stop_loss_price:
                                    pos.stop_loss_price = lock_px
                                    pos.breakeven_triggered = True
                            elif ltp <= pos.average_entry_price - (tgt_dist * Decimal("0.60")):
                                lock_px = max(
                                    Decimal("0.05"),
                                    _round_to_tick(pos.average_entry_price - (tgt_dist * Decimal("0.35"))),
                                )
                                if lock_px < pos.stop_loss_price:
                                    pos.stop_loss_price = lock_px
                                    pos.breakeven_triggered = True
                    if (
                        pos.breakeven_triggered
                        and pos.trailing_sl_pct is not None
                        and pos.highest_favorable_price is not None
                    ):
                        trailed = _round_to_tick(
                            pos.highest_favorable_price * (Decimal("1") + pos.trailing_sl_pct / Decimal("100"))
                        )
                        if trailed < pos.stop_loss_price:
                            pos.stop_loss_price = trailed

            mtm_updates.append(
                {
                    "position_id": str(pos.id),
                    "trading_symbol": pos.trading_symbol,
                    "current_price": str(pos.current_price),
                    "stop_loss_price": str(pos.stop_loss_price),
                    "unrealized_pnl_inr": str(pos.unrealized_pnl_inr),
                }
            )

            reason: str | None = None
            expiry_date = inst.expiry_date if inst else None

            if sl_hit:
                reason = "LIVE_STOP_LOSS_TRIGGERED"
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.STOP_LOSS_TRIGGERED,
                    severity="WARNING",
                    title="Live Stop-Loss Triggered",
                    message=f"{pos.trading_symbol} hit live SL ₹{pos.stop_loss_price} @ LTP ₹{ltp}",
                    dedup_key=f"live-sl-{pos.id}",
                    payload={"position_id": str(pos.id), "trading_symbol": pos.trading_symbol, "mode": "LIVE"},
                )
            elif tgt_hit:
                reason = "LIVE_TARGET_REACHED"
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.TARGET_REACHED,
                    title="Live Target Reached",
                    message=f"{pos.trading_symbol} hit live Target ₹{pos.target_price} @ LTP ₹{ltp}",
                    dedup_key=f"live-tgt-{pos.id}",
                    payload={"position_id": str(pos.id), "trading_symbol": pos.trading_symbol, "mode": "LIVE"},
                )
            elif expiry_date is not None and expiry_date < now_ist.date():
                reason = "LIVE_EXPIRY_SETTLEMENT"
            elif expiry_date is not None and expiry_date == now_ist.date() and now_ist.time() >= time(15, 15):
                reason = "LIVE_EXPIRY_SQUAREOFF"
            elif (
                pos.holding_mode.upper() != "SWING"
                and pos.product_type.upper() == "INTRADAY"
                and now_ist.time() >= time(15, 15)
            ):
                reason = "LIVE_EOD_INTRADAY_SQUAREOFF"

            if reason is not None:
                res = await submit_live_position_exit(
                    db,
                    broker=self.broker,
                    pos=pos,
                    user_id=user_id,
                    reason=reason,
                )
                exited.append(res)

        await db.commit()
        if mtm_updates:
            await ws_hub.broadcast(
                f"user:{user_id}:positions",
                "POSITION_MTM_UPDATE",
                {"positions": mtm_updates},
            )
        return {
            "reconciled": reconcile_summary,
            "checked_positions": len(positions),
            "exited": exited,
        }
