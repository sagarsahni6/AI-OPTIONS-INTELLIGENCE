from __future__ import annotations

import contextlib
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerAdapter, BrokerOrderRequest
from app.core.config import get_settings
from app.core.exceptions import BrokerError, ConflictError
from app.core.logging import get_logger
from app.core.time_utils import NSE_EXPIRY_POSITION_FLATTEN, NSE_INTRADAY_SQUAREOFF, to_ist, utc_now
from app.execution.live_exit import submit_live_position_exit
from app.execution.reconciler import reconcile_orders_and_trades
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument
from app.models.trading import BrokerOrder, Position
from app.notifications.service import NotificationService, NotificationType
from app.risk.exit_discipline import (
    compute_basket_net_credit_inr,
    evaluate_0dte_flatten_due,
    evaluate_monthly_roll_exit,
    evaluate_premium_exit_discipline,
)
from app.websocket.hub import publish_ws_event

logger = get_logger(__name__)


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
        spot_by_u: dict[str, Decimal | None] = {}
        live_baskets: dict[uuid.UUID, list[tuple[Position, Instrument | None]]] = {}

        for pos in positions:
            inst = await db.scalar(select(Instrument).where(Instrument.token == pos.symbol_token))
            u_key = (pos.underlying_name or (inst.underlying_name if inst else "")).strip().upper()
            if u_key and u_key not in spot_by_u:
                spot_by_u[u_key] = None
                with contextlib.suppress(Exception):
                    s_inst = await self.market_svc.get_instrument(db, u_key)
                    s_q = await self.broker.get_quote(s_inst.exchange, s_inst.token, s_inst.trading_symbol)
                    if s_q.ltp > Decimal("0"):
                        spot_by_u[u_key] = s_q.ltp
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
                    pos.initial_stop_loss_price if pos.initial_stop_loss_price is not None else pos.stop_loss_price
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
                        if not pos.breakeven_triggered and ltp >= pos.average_entry_price + (
                            init_risk * Decimal("0.90")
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
                        if not pos.breakeven_triggered and ltp <= pos.average_entry_price - (
                            init_risk * Decimal("0.90")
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

            # Sync trailed broker-side STOPLOSS_LIMIT trigger when SL ratchets
            if pos.sl_broker_order_id and pos.stop_loss_price > Decimal("0"):
                sl_order = await db.scalar(
                    select(BrokerOrder).where(BrokerOrder.broker_order_id == pos.sl_broker_order_id)
                )
                new_trig = _round_to_tick(pos.stop_loss_price)
                if (
                    sl_order is not None
                    and sl_order.status in {"TRIGGER_PENDING", "OPEN", "SUBMITTED", "PENDING_FILL"}
                    and sl_order.trigger_price != new_trig
                ):
                    sl_side = "SELL" if pos.side.upper() == "BUY" else "BUY"
                    _sl_settings = get_settings()
                    sl_order_type = (_sl_settings.broker_sl_order_type or "STOPLOSS_LIMIT").strip().upper()
                    if sl_order_type not in {"STOPLOSS_LIMIT", "STOPLOSS_MARKET"}:
                        sl_order_type = "STOPLOSS_LIMIT"
                    _buffer = _sl_settings.broker_sl_limit_buffer_pct / Decimal("100")
                    new_limit = (
                        max(Decimal("0.05"), _round_to_tick(new_trig * (Decimal("1") - _buffer)))
                        if sl_side == "SELL"
                        else _round_to_tick(new_trig * (Decimal("1") + _buffer))
                    )
                    if sl_order_type == "STOPLOSS_MARKET":
                        new_limit = Decimal("0.00")
                    try:
                        mod_res = await self.broker.modify_order(
                            pos.sl_broker_order_id,
                            BrokerOrderRequest(
                                exchange=pos.exchange,
                                trading_symbol=pos.trading_symbol,
                                symbol_token=pos.symbol_token,
                                side=sl_side,
                                order_type=sl_order_type,
                                product_type=pos.product_type,
                                variety="STOPLOSS",
                                duration="DAY",
                                quantity=pos.quantity,
                                price=new_limit,
                                trigger_price=new_trig,
                                order_tag=sl_order.order_tag,
                                idempotency_key=f"sl-mod-{pos.id}-{new_trig}",
                            ),
                        )
                        if mod_res.accepted:
                            sl_order.trigger_price = new_trig
                            sl_order.limit_price = new_limit
                    except (BrokerError, Exception) as exc:
                        logger.warning("sl_modify_failed", position_id=str(pos.id), error=str(exc))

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
                    message=(
                        f"{pos.trading_symbol} hit live SL ₹{pos.stop_loss_price} "
                        f"@ LTP ₹{ltp} · Est. P&L ₹{pos.unrealized_pnl_inr}"
                    ),
                    dedup_key=f"live-sl-{pos.id}",
                    payload={
                        "position_id": str(pos.id),
                        "trading_symbol": pos.trading_symbol,
                        "net_pnl_inr": str(pos.unrealized_pnl_inr),
                        "mode": "LIVE",
                    },
                )
            elif tgt_hit:
                reason = "LIVE_TARGET_REACHED"
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.TARGET_REACHED,
                    title="Live Target Reached",
                    message=(
                        f"{pos.trading_symbol} hit live Target ₹{pos.target_price} "
                        f"@ LTP ₹{ltp} · Est. P&L ₹{pos.unrealized_pnl_inr}"
                    ),
                    dedup_key=f"live-tgt-{pos.id}",
                    payload={
                        "position_id": str(pos.id),
                        "trading_symbol": pos.trading_symbol,
                        "net_pnl_inr": str(pos.unrealized_pnl_inr),
                        "mode": "LIVE",
                    },
                )
            elif expiry_date is not None and expiry_date < now_ist.date():
                reason = "LIVE_EXPIRY_SETTLEMENT"
            elif evaluate_0dte_flatten_due(expiry_date, now_ist):
                reason = "ZERO_DTE_1515_FLATTEN"
            elif (
                expiry_date is not None
                and expiry_date == now_ist.date()
                and now_ist.time() >= NSE_EXPIRY_POSITION_FLATTEN
            ):
                reason = "LIVE_EXPIRY_SQUAREOFF"
            elif (
                pos.holding_mode.upper() != "SWING"
                and pos.product_type.upper() == "INTRADAY"
                and now_ist.time() >= NSE_INTRADAY_SQUAREOFF
            ):
                reason = "LIVE_EOD_INTRADAY_SQUAREOFF"
            else:
                roll_live = evaluate_monthly_roll_exit(
                    holding_mode=pos.holding_mode,
                    expiry_date=expiry_date,
                    opened_at_utc=pos.opened_at,
                    now_ist=now_ist,
                    net_pnl_inr=pos.unrealized_pnl_inr,
                    net_credit_inr=(pos.average_entry_price * Decimal(pos.quantity)) if not is_buy else Decimal("0.00"),
                )
                if roll_live:
                    reason = roll_live

            if reason is None and pos.initial_stop_loss_price is not None and pos.stop_loss_price > Decimal("0"):
                initial_dist = abs(pos.average_entry_price - pos.initial_stop_loss_price)
                remaining_dist = abs(ltp - pos.stop_loss_price)
                if initial_dist > Decimal("0") and remaining_dist <= initial_dist * Decimal("0.20"):
                    await self.notifier.emit(
                        db,
                        user_id=user_id,
                        event_type=NotificationType.NEAR_STOP_LOSS,
                        severity="WARNING",
                        title="Live Position Near Stop-Loss",
                        message=(
                            f"{pos.trading_symbol} is within 20% of its live stop-loss "
                            f"(LTP ₹{ltp}, SL ₹{pos.stop_loss_price}) · Est. P&L ₹{pos.unrealized_pnl_inr}"
                        ),
                        dedup_key=f"live-near-sl-{pos.id}-{now_ist.date().isoformat()}",
                        payload={
                            "position_id": str(pos.id),
                            "trading_symbol": pos.trading_symbol,
                            "net_pnl_inr": str(pos.unrealized_pnl_inr),
                            "mode": "LIVE",
                        },
                    )

            if reason is None and pos.basket_id is not None:
                live_baskets.setdefault(pos.basket_id, []).append((pos, inst))
                continue

            if reason is not None:
                try:
                    res = await submit_live_position_exit(
                        db,
                        broker=self.broker,
                        pos=pos,
                        user_id=user_id,
                        reason=reason,
                    )
                    exited.append(res)
                except ConflictError:
                    continue

        for _bid, leg_pairs in live_baskets.items():
            head_pos, head_inst = leg_pairs[0]
            legs_meta = [
                {
                    "side": p_r.side,
                    "option_type": i_r.option_type if i_r else "",
                    "strike_price": i_r.strike_price if i_r else None,
                    "expiry_date": i_r.expiry_date if i_r else None,
                    "quantity": p_r.quantity,
                    "entry_price": p_r.average_entry_price,
                    "current_price": p_r.current_price,
                }
                for p_r, i_r in leg_pairs
            ]
            net_basket_pnl = sum((p_r.unrealized_pnl_inr for p_r, _ in leg_pairs), Decimal("0.00"))
            b_credit = compute_basket_net_credit_inr(legs_meta)
            u_k = (head_pos.underlying_name or (head_inst.underlying_name if head_inst else "")).strip().upper()
            b_reason = evaluate_monthly_roll_exit(
                holding_mode=head_pos.holding_mode,
                expiry_date=head_inst.expiry_date if head_inst else None,
                opened_at_utc=head_pos.opened_at,
                now_ist=now_ist,
                net_pnl_inr=net_basket_pnl,
                net_credit_inr=b_credit,
            ) or evaluate_premium_exit_discipline(
                strategy_code=head_pos.strategy_code,
                legs_meta=legs_meta,
                spot_price=spot_by_u.get(u_k),
                net_pnl_inr=net_basket_pnl,
                now_ist=now_ist,
            )
            if (
                b_reason in {"SHORT_STRIKE_TOUCH_EXIT", "SHORT_LEG_DELTA_BREACH_EXIT"}
                and get_settings().condor_adjustment_enabled
                and len(leg_pairs) == 4
            ):
                staged = await self._try_stage_condor_adjustment(
                    db,
                    user_id=user_id,
                    basket_id=_bid,
                    leg_pairs=leg_pairs,
                    legs_meta=legs_meta,
                    spot=spot_by_u.get(u_k),
                )
                if staged:
                    b_reason = None
            if b_reason is not None:
                for p_r, _ in leg_pairs:
                    if p_r.status != "OPEN":
                        continue
                    try:
                        res = await submit_live_position_exit(
                            db,
                            broker=self.broker,
                            pos=p_r,
                            user_id=user_id,
                            reason=b_reason,
                        )
                        exited.append(res)
                    except ConflictError:
                        continue

        await db.commit()
        if mtm_updates:
            await publish_ws_event(
                f"user:{user_id}:positions",
                "POSITION_MTM_UPDATE",
                {"positions": mtm_updates},
            )
        return {
            "reconciled": reconcile_summary,
            "checked_positions": len(positions),
            "exited": exited,
        }

    async def _try_stage_condor_adjustment(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        basket_id: uuid.UUID,
        leg_pairs: list[tuple[Position, Instrument | None]],
        legs_meta: list[dict[str, Any]],
        spot: Decimal | None,
    ) -> bool:
        """Stage a hash-bound adjustment proposal instead of a plain exit when the roll guards pass."""
        from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
        from app.execution.adjustment_engine import stage_adjustment_proposal
        from app.strategies.adjustment import build_untested_roll_candidate, evaluate_condor_adjustment

        if spot is None or len(leg_pairs) != 4:
            return False
        prior = (
            await db.scalars(
                select(BrokerOrder).where(
                    BrokerOrder.basket_id == basket_id,
                    BrokerOrder.order_purpose == "ADJUSTMENT",
                )
            )
        ).all()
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
        head_pos, head_inst = leg_pairs[0]
        candidate = await build_untested_roll_candidate(
            db,
            self.broker,
            underlying_name=(head_pos.underlying_name or (head_inst.underlying_name if head_inst else "NIFTY")),
            expiry_date=head_inst.expiry_date if head_inst else None,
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
            already_rolled=len(prior) > 0,
        )
        if not decision.should_roll:
            return False
        tested_short = shorts.get(decision.tested_side or "", {})
        try:
            await stage_adjustment_proposal(
                db,
                self.broker,
                user_id=user_id,
                basket_id=str(basket_id),
                adjustment_rule="ROLL_TESTED_SIDE",
                adjustment_decision={
                    "tested_strike": tested_short.get("strike_price"),
                    "tested_option_type": decision.tested_side,
                    "tested_short_delta": decision.tested_short_delta,
                    "roll_credit_inr": decision.roll_credit_inr,
                    "original_credit_inr": original_credit,
                    "original_max_loss_inr": decision.original_max_loss_inr,
                    "post_roll_max_loss_inr": decision.post_roll_max_loss_inr,
                    "new_strikes": (
                        [candidate.get("new_short_strike"), candidate.get("new_long_strike")] if candidate else None
                    ),
                    "rolls_used": len(prior),
                },
            )
        except Exception as exc:
            logger.warning("condor_adjustment_stage_failed", basket_id=str(basket_id), error=str(exc))
            return False
        return True
