from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.brokers.base import BrokerAdapter, BrokerOrderRequest, BrokerOrderResult, BrokerQuote


@dataclass(slots=True)
class SmartLimitChaseConfig:
    enabled: bool = True
    max_attempts: int = 3
    interval_ms: int = 800
    max_slippage_bps: Decimal = Decimal("25.0")


def _quantize_tick(val: Decimal, tick: Decimal = Decimal("0.05")) -> Decimal:
    steps = (val / tick).quantize(Decimal("1"))
    return max(tick, (steps * tick).quantize(Decimal("0.05")))


async def execute_with_smart_limit_chase(
    broker: BrokerAdapter,
    order: BrokerOrderRequest,
    *,
    quote: BrokerQuote | None = None,
    config: SmartLimitChaseConfig | None = None,
) -> tuple[BrokerOrderResult, dict[str, Any]]:
    """Submit LIMIT orders near mid-price and step progressively toward best quote to reduce slippage."""
    cfg = config or SmartLimitChaseConfig()
    if (not cfg.enabled) or order.order_type.upper() != "LIMIT" or quote is None:
        res = await broker.place_order(order)
        return res, {
            "smart_chase_used": False,
            "attempts": 1,
            "initial_price": str(order.price),
            "final_price": str(order.price),
            "slippage_saved_inr": "0.00",
        }

    bid = quote.bid_price or quote.ltp
    ask = quote.ask_price or quote.ltp
    spread = max(Decimal("0.00"), ask - bid)
    if spread <= Decimal("0.05"):
        res = await broker.place_order(order)
        return res, {
            "smart_chase_used": False,
            "attempts": 1,
            "initial_price": str(order.price),
            "final_price": str(order.price),
            "slippage_saved_inr": "0.00",
        }

    is_buy = order.side.upper() == "BUY"
    aggressive_px = ask if is_buy else bid
    total_bid_qty = sum(int(b.quantity) for b in (quote.bids or [])) if quote.bids else int(quote.bid_qty or 0)
    total_ask_qty = sum(int(a.quantity) for a in (quote.asks or [])) if quote.asks else int(quote.ask_qty or 0)
    depth_denom = total_bid_qty + total_ask_qty
    depth_imbalance = ((total_bid_qty - total_ask_qty) / depth_denom) if depth_denom > 0 else 0.0

    # Depth-aware initial anchor: step closer to touch when order-book pressure opposes passive fill
    if is_buy:
        if depth_imbalance >= 0.35:
            start_frac = Decimal("0.70")
        elif depth_imbalance <= -0.35:
            start_frac = Decimal("0.20")
        else:
            start_frac = Decimal("0.50")
        mid_px = _quantize_tick(bid + (spread * start_frac))
    else:
        if depth_imbalance <= -0.35:
            start_frac = Decimal("0.30")
        elif depth_imbalance >= 0.35:
            start_frac = Decimal("0.80")
        else:
            start_frac = Decimal("0.50")
        mid_px = _quantize_tick(bid + (spread * start_frac))

    max_slip_pts = (aggressive_px * (cfg.max_slippage_bps / Decimal("10000"))).quantize(Decimal("0.05"))
    cap_px = (
        aggressive_px + max_slip_pts if is_buy else max(Decimal("0.05"), aggressive_px - max_slip_pts)
    )

    first_req = order.model_copy(update={"price": mid_px})
    res = await broker.place_order(first_req)
    attempts = 1
    current_px = mid_px
    status_upper = (res.status or "").upper()
    terminal_statuses = {"FILLED", "COMPLETE", "EXECUTED", "REJECTED"}

    if res.accepted and res.broker_order_id and status_upper not in terminal_statuses and not res.uncertain:
        for attempt_idx in range(2, max(2, cfg.max_attempts) + 1):
            await asyncio.sleep(cfg.interval_ms / 1000.0)
            st = await broker.get_order_status(res.broker_order_id)
            if st is not None and st.status.upper() in terminal_statuses:
                current_px = st.average_price or current_px
                break
            frac = Decimal(attempt_idx - 1) / Decimal(max(1, cfg.max_attempts - 1))
            step_target = mid_px + ((aggressive_px - mid_px) * frac)
            next_px = _quantize_tick(step_target)
            if is_buy:
                next_px = min(cap_px, next_px)
            else:
                next_px = max(cap_px, next_px)
            attempts = attempt_idx
            mod_res = await broker.modify_order(
                res.broker_order_id,
                order.model_copy(update={"price": next_px}),
            )
            current_px = next_px
            res = mod_res
            if (res.status or "").upper() in terminal_statuses or res.uncertain:
                break

    saved_pts = max(Decimal("0.00"), aggressive_px - current_px if is_buy else current_px - aggressive_px)
    return res, {
        "smart_chase_used": True,
        "attempts": attempts,
        "depth_imbalance": round(depth_imbalance, 3),
        "initial_price": str(mid_px),
        "final_price": str(current_px),
        "slippage_saved_inr": str((saved_pts * Decimal(order.quantity)).quantize(Decimal("0.01"))),
    }
    saved_inr = (saved_pts * Decimal(order.quantity)).quantize(Decimal("0.01"))
    return res, {
        "smart_chase_used": True,
        "attempts": attempts,
        "initial_price": str(mid_px),
        "final_price": str(current_px),
        "aggressive_benchmark_price": str(aggressive_px),
        "slippage_saved_inr": str(saved_inr),
    }
