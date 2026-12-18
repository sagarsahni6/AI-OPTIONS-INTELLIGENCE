from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.brokers.base import BrokerAdapter, BrokerOrderRequest, BrokerOrderResult, BrokerQuote
from app.core.config import get_settings
from app.core.exceptions import SafetyViolationError
from app.core.time_utils import utc_now

_INDEX_UNDERLYINGS = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"})
_TERMINAL_ORDER_STATUSES = frozenset({"FILLED", "COMPLETE", "EXECUTED", "REJECTED", "CANCELLED"})


@dataclass(slots=True)
class SmartLimitChaseConfig:
    enabled: bool = True
    max_attempts: int = 3
    interval_ms: int = 800
    max_slippage_bps: Decimal = Decimal("25.0")
    max_duration_seconds: float | None = None


@dataclass(slots=True)
class MarketableLimitExitConfig:
    band_pct: Decimal = Decimal("0.75")
    max_steps: int = 3
    max_duration_seconds: float = 90.0
    step_interval_seconds: float | None = None


def _quantize_tick(val: Decimal, tick: Decimal = Decimal("0.05")) -> Decimal:
    steps = (val / tick).quantize(Decimal("1"))
    return max(tick, (steps * tick).quantize(Decimal("0.05")))


def compute_arrival_mid(quote: BrokerQuote | None, fallback: Decimal | None = None) -> Decimal | None:
    """Compute arrival mid-price from top-of-book bid/ask with graceful fallback."""
    if quote is None:
        return fallback
    bid = quote.bid_price or Decimal("0.00")
    ask = quote.ask_price or Decimal("0.00")
    if bid > Decimal("0") and ask > Decimal("0"):
        return _quantize_tick((bid + ask) / Decimal("2"))
    if quote.ltp > Decimal("0"):
        return _quantize_tick(quote.ltp)
    return fallback


def resolve_protection_band_pct(
    instrument_type: str | None = None,
    exchange: str | None = None,
    underlying_name: str | None = None,
) -> Decimal:
    """Return regulatory/execution protection band % (0.75% index options, 1.50% stock options)."""
    s = get_settings()
    inst_u = (instrument_type or "").strip().upper()
    und_u = (underlying_name or "").strip().upper()
    exch_u = (exchange or "").strip().upper()
    is_index = inst_u in {"OPTIDX", "FUTIDX", "INDEX"} or und_u in _INDEX_UNDERLYINGS
    if is_index and exch_u in {"", "NFO", "BFO", "NSE", "BSE"}:
        return Decimal(str(s.marketable_limit_index_band_pct))
    return Decimal(str(s.marketable_limit_stock_band_pct))


def _assert_algo_order_compliant(order: BrokerOrderRequest) -> None:
    if order.order_type.upper() in {"MARKET", "STOPLOSS_MARKET"}:
        raise SafetyViolationError(
            f"Algo {order.order_type.upper()} orders are prohibited; use marketable LIMIT orders.",
            code="ALGO_ORDER_TYPE_FORBIDDEN",
        )
    if order.duration.upper() == "IOC":
        raise SafetyViolationError(
            "IOC duration is prohibited on algo orders; use DAY marketable-limit orders.",
            code="ALGO_ORDER_TYPE_FORBIDDEN",
        )


def _step_interval_for_chase(cfg: SmartLimitChaseConfig, steps: int) -> float:
    interval_s = max(0.0, float(cfg.interval_ms) / 1000.0)
    if cfg.max_duration_seconds is not None and steps > 1:
        interval_s = min(interval_s, max(0.0, float(cfg.max_duration_seconds) / float(steps - 1)))
    return interval_s


async def execute_with_smart_limit_chase(
    broker: BrokerAdapter,
    order: BrokerOrderRequest,
    *,
    quote: BrokerQuote | None = None,
    config: SmartLimitChaseConfig | None = None,
) -> tuple[BrokerOrderResult, dict[str, Any]]:
    """Submit LIMIT orders near mid-price and step progressively toward best quote to reduce slippage."""
    _assert_algo_order_compliant(order)
    cfg = config or SmartLimitChaseConfig()
    arrival_mid = compute_arrival_mid(quote, fallback=order.price if order.price > Decimal("0") else None)
    steps_audit: list[dict[str, Any]] = []

    if (not cfg.enabled) or order.order_type.upper() != "LIMIT" or quote is None:
        normalized_req = order.model_copy(update={"order_type": "LIMIT", "duration": "DAY"})
        res = await broker.place_order(normalized_req)
        steps_audit.append(
            {
                "step": 1,
                "action": "PLACE",
                "price": str(normalized_req.price),
                "status": res.status,
                "broker_order_id": res.broker_order_id,
                "timestamp_utc": utc_now().isoformat(),
            }
        )
        return res, {
            "smart_chase_used": False,
            "attempts": 1,
            "arrival_mid": str(arrival_mid) if arrival_mid is not None else None,
            "initial_price": str(normalized_req.price),
            "final_price": str(normalized_req.price),
            "slippage_saved_inr": "0.00",
            "steps": steps_audit,
        }

    bid = quote.bid_price or quote.ltp
    ask = quote.ask_price or quote.ltp
    spread = max(Decimal("0.00"), ask - bid)
    if spread <= Decimal("0.05"):
        normalized_req = order.model_copy(update={"order_type": "LIMIT", "duration": "DAY"})
        res = await broker.place_order(normalized_req)
        steps_audit.append(
            {
                "step": 1,
                "action": "PLACE",
                "price": str(normalized_req.price),
                "status": res.status,
                "broker_order_id": res.broker_order_id,
                "timestamp_utc": utc_now().isoformat(),
            }
        )
        return res, {
            "smart_chase_used": False,
            "attempts": 1,
            "arrival_mid": str(arrival_mid) if arrival_mid is not None else None,
            "initial_price": str(normalized_req.price),
            "final_price": str(normalized_req.price),
            "slippage_saved_inr": "0.00",
            "steps": steps_audit,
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

    max_attempts = max(1, int(cfg.max_attempts))
    first_req = order.model_copy(update={"order_type": "LIMIT", "duration": "DAY", "price": mid_px})
    res = await broker.place_order(first_req)
    attempts = 1
    current_px = mid_px
    status_upper = (res.status or "").upper()
    steps_audit.append(
        {
            "step": 1,
            "action": "PLACE",
            "price": str(mid_px),
            "status": res.status,
            "broker_order_id": res.broker_order_id,
            "timestamp_utc": utc_now().isoformat(),
        }
    )

    if res.accepted and res.broker_order_id and status_upper not in _TERMINAL_ORDER_STATUSES and not res.uncertain:
        started_at = time.monotonic()
        interval_s = _step_interval_for_chase(cfg, max_attempts)
        for attempt_idx in range(2, max(2, max_attempts) + 1):
            if cfg.max_duration_seconds is not None and (time.monotonic() - started_at) >= cfg.max_duration_seconds:
                break
            await asyncio.sleep(interval_s)
            st = await broker.get_order_status(res.broker_order_id)
            if st is not None and st.status.upper() in _TERMINAL_ORDER_STATUSES:
                current_px = st.average_price or current_px
                steps_audit.append(
                    {
                        "step": attempt_idx,
                        "action": "POLL_TERMINAL",
                        "price": str(current_px),
                        "status": st.status.upper(),
                        "broker_order_id": res.broker_order_id,
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                break
            frac = Decimal(attempt_idx - 1) / Decimal(max(1, max_attempts - 1))
            step_target = mid_px + ((aggressive_px - mid_px) * frac)
            next_px = _quantize_tick(step_target)
            next_px = min(cap_px, next_px) if is_buy else max(cap_px, next_px)
            attempts = attempt_idx
            mod_res = await broker.modify_order(
                res.broker_order_id,
                order.model_copy(update={"order_type": "LIMIT", "duration": "DAY", "price": next_px}),
            )
            if not mod_res.accepted and not mod_res.uncertain:
                st_after = await broker.get_order_status(res.broker_order_id)
                if st_after is not None and st_after.status.upper() in {"FILLED", "COMPLETE", "EXECUTED"}:
                    current_px = st_after.average_price or current_px
                    res = BrokerOrderResult(
                        accepted=True,
                        uncertain=False,
                        broker_order_id=res.broker_order_id,
                        status=st_after.status.upper(),
                        message=f"Filled before modify ({st_after.status.upper()})",
                        raw_response=st_after.raw_payload,
                    )
                    steps_audit.append(
                        {
                            "step": attempt_idx,
                            "action": "POLL_FILLED_ON_MODIFY",
                            "price": str(current_px),
                            "status": st_after.status.upper(),
                            "broker_order_id": res.broker_order_id,
                            "timestamp_utc": utc_now().isoformat(),
                        }
                    )
                    break
            current_px = next_px
            res = mod_res
            steps_audit.append(
                {
                    "step": attempt_idx,
                    "action": "MODIFY",
                    "price": str(next_px),
                    "status": res.status,
                    "broker_order_id": res.broker_order_id,
                    "timestamp_utc": utc_now().isoformat(),
                }
            )
            if (res.status or "").upper() in _TERMINAL_ORDER_STATUSES or res.uncertain:
                break

    saved_pts = max(Decimal("0.00"), aggressive_px - current_px if is_buy else current_px - aggressive_px)
    saved_inr = (saved_pts * Decimal(order.quantity)).quantize(Decimal("0.01"))
    return res, {
        "smart_chase_used": True,
        "attempts": attempts,
        "depth_imbalance": round(depth_imbalance, 3),
        "arrival_mid": str(arrival_mid) if arrival_mid is not None else None,
        "initial_price": str(mid_px),
        "final_price": str(current_px),
        "aggressive_benchmark_price": str(aggressive_px),
        "slippage_saved_inr": str(saved_inr),
        "steps": steps_audit,
    }


async def execute_marketable_limit_exit(
    broker: BrokerAdapter,
    order: BrokerOrderRequest,
    *,
    quote: BrokerQuote,
    config: MarketableLimitExitConfig | None = None,
) -> tuple[BrokerOrderResult, dict[str, Any]]:
    """Exit/flatten via marketable LIMIT DAY orders with protection band, <=3 re-price steps, <=90s, hard cap."""
    _assert_algo_order_compliant(order)
    cfg = config or MarketableLimitExitConfig()
    max_steps = max(1, min(3, int(cfg.max_steps)))
    max_duration_s = max(0.05, min(90.0, float(cfg.max_duration_seconds)))
    band_pct = max(Decimal("0.05"), Decimal(cfg.band_pct))
    band_frac = band_pct / Decimal("100")

    is_buy = order.side.upper() == "BUY"
    opp_quote = (quote.ask_price if is_buy else quote.bid_price) or quote.ltp
    if opp_quote <= Decimal("0"):
        opp_quote = max(Decimal("0.05"), quote.ltp)
    arrival_mid = compute_arrival_mid(quote, fallback=opp_quote)

    worst_cap = (
        _quantize_tick(opp_quote * (Decimal("1.0") + band_frac))
        if is_buy
        else max(Decimal("0.05"), _quantize_tick(opp_quote * (Decimal("1.0") - band_frac)))
    )

    if max_steps == 1:
        step_fractions = [Decimal("1.00")]
    elif max_steps == 2:
        step_fractions = [Decimal("0.50"), Decimal("1.00")]
    else:
        step_fractions = [Decimal("0.35"), Decimal("0.70"), Decimal("1.00")]

    def _price_for_fraction(frac: Decimal) -> Decimal:
        factor = (Decimal("1.0") + band_frac * frac) if is_buy else (Decimal("1.0") - band_frac * frac)
        candidate = _quantize_tick(opp_quote * factor)
        return min(worst_cap, candidate) if is_buy else max(worst_cap, candidate)

    step1_px = _price_for_fraction(step_fractions[0])
    step1_req = order.model_copy(update={"order_type": "LIMIT", "duration": "DAY", "price": step1_px})
    started_at = time.monotonic()
    res = await broker.place_order(step1_req)
    current_px = step1_px
    steps_audit: list[dict[str, Any]] = [
        {
            "step": 1,
            "action": "PLACE",
            "price": str(step1_px),
            "worst_cap": str(worst_cap),
            "band_fraction": str(step_fractions[0]),
            "status": res.status,
            "broker_order_id": res.broker_order_id,
            "message": res.message,
            "timestamp_utc": utc_now().isoformat(),
        }
    ]

    interval_s = (
        max(0.0, float(cfg.step_interval_seconds))
        if cfg.step_interval_seconds is not None
        else min(25.0, max_duration_s / float(max(1, max_steps)))
    )

    status_upper = (res.status or "").upper()
    if (
        res.accepted
        and res.broker_order_id
        and status_upper not in _TERMINAL_ORDER_STATUSES
        and not res.uncertain
    ):
        broker_order_id = res.broker_order_id
        for step_idx in range(2, max_steps + 1):
            elapsed = time.monotonic() - started_at
            remaining_s = max_duration_s - elapsed
            if remaining_s <= 0.0:
                break
            await asyncio.sleep(min(interval_s, remaining_s))
            st = await broker.get_order_status(broker_order_id)
            if st is not None and st.status.upper() in _TERMINAL_ORDER_STATUSES:
                current_px = st.average_price or current_px
                res = BrokerOrderResult(
                    accepted=st.status.upper() not in {"REJECTED", "CANCELLED"},
                    uncertain=False,
                    broker_order_id=broker_order_id,
                    status=st.status.upper(),
                    message=f"Filled/closed during marketable-limit poll ({st.status.upper()})",
                    raw_response=st.raw_payload,
                )
                steps_audit.append(
                    {
                        "step": step_idx,
                        "action": "POLL_TERMINAL",
                        "price": str(current_px),
                        "worst_cap": str(worst_cap),
                        "status": st.status.upper(),
                        "broker_order_id": broker_order_id,
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                break

            next_px = _price_for_fraction(step_fractions[step_idx - 1])
            mod_req = order.model_copy(update={"order_type": "LIMIT", "duration": "DAY", "price": next_px})
            mod_res = await broker.modify_order(broker_order_id, mod_req)
            if not mod_res.accepted and not mod_res.uncertain:
                st_after = await broker.get_order_status(broker_order_id)
                if st_after is not None and st_after.status.upper() in {"FILLED", "COMPLETE", "EXECUTED"}:
                    current_px = st_after.average_price or current_px
                    res = BrokerOrderResult(
                        accepted=True,
                        uncertain=False,
                        broker_order_id=broker_order_id,
                        status=st_after.status.upper(),
                        message=f"Filled before modify ({st_after.status.upper()})",
                        raw_response=st_after.raw_payload,
                    )
                    steps_audit.append(
                        {
                            "step": step_idx,
                            "action": "POLL_FILLED_ON_MODIFY",
                            "price": str(current_px),
                            "worst_cap": str(worst_cap),
                            "status": st_after.status.upper(),
                            "broker_order_id": broker_order_id,
                            "timestamp_utc": utc_now().isoformat(),
                        }
                    )
                    break
            current_px = next_px
            res = mod_res
            steps_audit.append(
                {
                    "step": step_idx,
                    "action": "MODIFY",
                    "price": str(next_px),
                    "worst_cap": str(worst_cap),
                    "band_fraction": str(step_fractions[step_idx - 1]),
                    "status": res.status,
                    "broker_order_id": res.broker_order_id or broker_order_id,
                    "message": res.message,
                    "timestamp_utc": utc_now().isoformat(),
                }
            )
            if (res.status or "").upper() in _TERMINAL_ORDER_STATUSES or res.uncertain or not res.accepted:
                break

    return res, {
        "engine": "MARKETABLE_LIMIT_EXIT",
        "order_type": "LIMIT",
        "duration": "DAY",
        "band_pct": str(band_pct),
        "arrival_mid": str(arrival_mid) if arrival_mid is not None else None,
        "opposite_quote": str(opp_quote),
        "worst_cap_price": str(worst_cap),
        "initial_price": str(step1_px),
        "final_price": str(current_px),
        "steps_executed": len(steps_audit),
        "max_steps": max_steps,
        "max_duration_seconds": max_duration_s,
        "steps": steps_audit,
    }
