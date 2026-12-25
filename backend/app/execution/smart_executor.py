from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.brokers.base import (
    BrokerAdapter,
    BrokerOrderRequest,
    BrokerOrderResult,
    BrokerQuote,
    normalize_broker_order_status,
)
from app.core.config import get_settings
from app.core.exceptions import SafetyViolationError
from app.core.time_utils import utc_now

_INDEX_UNDERLYINGS = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"})
_TERMINAL_ORDER_STATUSES = frozenset({"FILLED", "COMPLETE", "EXECUTED", "REJECTED", "CANCELLED"})


def _norm(status: str | None) -> str:
    """Canonical broker status (CRIT-01 defense in depth)."""
    return normalize_broker_order_status(status)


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
    status_upper = _norm(res.status)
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
        live_order_id = res.broker_order_id
        started_at = time.monotonic()
        interval_s = _step_interval_for_chase(cfg, max_attempts)
        # max_attempts == 1 means a single placement with no modify (L-02).
        for attempt_idx in range(2, max_attempts + 1):
            if cfg.max_duration_seconds is not None and (time.monotonic() - started_at) >= cfg.max_duration_seconds:
                break
            await asyncio.sleep(interval_s)
            try:
                st = await broker.get_order_status(live_order_id)
            except Exception as exc:  # noqa: BLE001 - preserve live order id (H-14)
                steps_audit.append(
                    {
                        "step": attempt_idx,
                        "action": "POLL_ERROR",
                        "price": str(current_px),
                        "status": "UNCERTAIN",
                        "broker_order_id": res.broker_order_id,
                        "error": str(exc),
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                res = BrokerOrderResult(
                    accepted=True,
                    uncertain=True,
                    broker_order_id=res.broker_order_id,
                    status="UNCERTAIN",
                    message=f"Order-status poll failed; order may be live: {exc}",
                )
                break
            if st is not None and _norm(st.status) in _TERMINAL_ORDER_STATUSES:
                current_px = st.average_price or current_px
                # Surface the polled terminal status (M-01): a REJECTED/
                # CANCELLED poll must not be masked by the place result.
                res = BrokerOrderResult(
                    accepted=_norm(st.status) not in {"REJECTED", "CANCELLED"},
                    uncertain=False,
                    broker_order_id=res.broker_order_id,
                    status=_norm(st.status),
                    message=f"Order reached terminal state during chase poll ({_norm(st.status)})",
                    raw_response=st.raw_payload,
                )
                steps_audit.append(
                    {
                        "step": attempt_idx,
                        "action": "POLL_TERMINAL",
                        "price": str(current_px),
                        "status": _norm(st.status),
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
            try:
                mod_res = await broker.modify_order(
                    live_order_id,
                    order.model_copy(update={"order_type": "LIMIT", "duration": "DAY", "price": next_px}),
                )
            except Exception as exc:  # noqa: BLE001 - preserve live order id (H-14)
                steps_audit.append(
                    {
                        "step": attempt_idx,
                        "action": "MODIFY_ERROR",
                        "price": str(current_px),
                        "status": "UNCERTAIN",
                        "broker_order_id": res.broker_order_id,
                        "error": str(exc),
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                res = BrokerOrderResult(
                    accepted=True,
                    uncertain=True,
                    broker_order_id=res.broker_order_id,
                    status="UNCERTAIN",
                    message=f"Modify failed with unknown outcome; original order may be live: {exc}",
                )
                break
            if mod_res.uncertain:
                steps_audit.append(
                    {
                        "step": attempt_idx,
                        "action": "MODIFY_UNCERTAIN",
                        "price": str(current_px),
                        "status": "UNCERTAIN",
                        "broker_order_id": res.broker_order_id,
                        "message": mod_res.message,
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                res = BrokerOrderResult(
                    accepted=True,
                    uncertain=True,
                    broker_order_id=mod_res.broker_order_id or res.broker_order_id,
                    status="UNCERTAIN",
                    message=mod_res.message or "Modify outcome uncertain; original order may be live",
                    raw_response=mod_res.raw_response,
                )
                break
            if not mod_res.accepted:
                # A rejected MODIFY does not kill the original order
                # (H-01): re-poll and report the original order's live
                # status. Never overwrite a live order with REJECTED.
                try:
                    st_after = await broker.get_order_status(live_order_id)
                except Exception:  # noqa: BLE001
                    st_after = None
                live_status = _norm(st_after.status) if st_after is not None else "OPEN"
                if st_after is not None and live_status in {"FILLED", "COMPLETE", "EXECUTED"}:
                    current_px = st_after.average_price or current_px
                    res = BrokerOrderResult(
                        accepted=True,
                        uncertain=False,
                        broker_order_id=res.broker_order_id,
                        status=live_status,
                        message=f"Filled before modify ({live_status})",
                        raw_response=st_after.raw_payload,
                    )
                    steps_audit.append(
                        {
                            "step": attempt_idx,
                            "action": "POLL_FILLED_ON_MODIFY",
                            "price": str(current_px),
                            "status": live_status,
                            "broker_order_id": res.broker_order_id,
                            "timestamp_utc": utc_now().isoformat(),
                        }
                    )
                    break
                if st_after is not None and live_status in {"REJECTED", "CANCELLED"}:
                    res = BrokerOrderResult(
                        accepted=False,
                        uncertain=False,
                        broker_order_id=res.broker_order_id,
                        status=live_status,
                        message=f"Original order is {live_status} (confirmed by poll after modify rejection)",
                        raw_response=st_after.raw_payload,
                    )
                    steps_audit.append(
                        {
                            "step": attempt_idx,
                            "action": "POLL_TERMINAL_ON_MODIFY",
                            "price": str(current_px),
                            "status": live_status,
                            "broker_order_id": res.broker_order_id,
                            "timestamp_utc": utc_now().isoformat(),
                        }
                    )
                    break
                steps_audit.append(
                    {
                        "step": attempt_idx,
                        "action": "MODIFY_REJECTED_ORDER_LIVE",
                        "price": str(current_px),
                        "status": live_status,
                        "broker_order_id": res.broker_order_id,
                        "message": mod_res.message,
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                res = BrokerOrderResult(
                    accepted=True,
                    uncertain=False,
                    broker_order_id=res.broker_order_id,
                    status=live_status,
                    message=f"Modify rejected ({mod_res.message}); original order remains live",
                    raw_response=st_after.raw_payload if st_after is not None else {},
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
            if _norm(res.status) in _TERMINAL_ORDER_STATUSES or res.uncertain:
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
        # Never price an exit at the tick floor on a dead quote (L-02):
        # a BUY-to-cover at ₹0.05 rests forever and strands the position.
        # Report UNCERTAIN so the caller escalates instead of submitting.
        return BrokerOrderResult(
            accepted=False,
            uncertain=True,
            broker_order_id=None,
            status="UNCERTAIN",
            message="Exit quote unavailable (non-positive opposite quote/LTP); exit not submitted",
        ), {
            "engine": "MARKETABLE_LIMIT_EXIT",
            "order_type": "LIMIT",
            "duration": "DAY",
            "band_pct": str(band_pct),
            "arrival_mid": None,
            "opposite_quote": str(opp_quote),
            "worst_cap_price": None,
            "initial_price": None,
            "final_price": None,
            "steps_executed": 0,
            "max_steps": max_steps,
            "max_duration_seconds": max_duration_s,
            "steps": [
                {
                    "step": 0,
                    "action": "ABORT_NO_QUOTE",
                    "status": "UNCERTAIN",
                    "timestamp_utc": utc_now().isoformat(),
                }
            ],
        }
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

    status_upper = _norm(res.status)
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
            try:
                st = await broker.get_order_status(broker_order_id)
            except Exception as exc:  # noqa: BLE001 - preserve live order id (H-14)
                steps_audit.append(
                    {
                        "step": step_idx,
                        "action": "POLL_ERROR",
                        "price": str(current_px),
                        "worst_cap": str(worst_cap),
                        "status": "UNCERTAIN",
                        "broker_order_id": broker_order_id,
                        "error": str(exc),
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                res = BrokerOrderResult(
                    accepted=True,
                    uncertain=True,
                    broker_order_id=broker_order_id,
                    status="UNCERTAIN",
                    message=f"Exit order-status poll failed; exit order may be live: {exc}",
                )
                break
            if st is not None and _norm(st.status) in _TERMINAL_ORDER_STATUSES:
                current_px = st.average_price or current_px
                res = BrokerOrderResult(
                    accepted=_norm(st.status) not in {"REJECTED", "CANCELLED"},
                    uncertain=False,
                    broker_order_id=broker_order_id,
                    status=_norm(st.status),
                    message=f"Filled/closed during marketable-limit poll ({_norm(st.status)})",
                    raw_response=st.raw_payload,
                )
                steps_audit.append(
                    {
                        "step": step_idx,
                        "action": "POLL_TERMINAL",
                        "price": str(current_px),
                        "worst_cap": str(worst_cap),
                        "status": _norm(st.status),
                        "broker_order_id": broker_order_id,
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                break

            next_px = _price_for_fraction(step_fractions[step_idx - 1])
            mod_req = order.model_copy(update={"order_type": "LIMIT", "duration": "DAY", "price": next_px})
            try:
                mod_res = await broker.modify_order(broker_order_id, mod_req)
            except Exception as exc:  # noqa: BLE001 - preserve live order id (H-14)
                steps_audit.append(
                    {
                        "step": step_idx,
                        "action": "MODIFY_ERROR",
                        "price": str(current_px),
                        "worst_cap": str(worst_cap),
                        "status": "UNCERTAIN",
                        "broker_order_id": broker_order_id,
                        "error": str(exc),
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                res = BrokerOrderResult(
                    accepted=True,
                    uncertain=True,
                    broker_order_id=broker_order_id,
                    status="UNCERTAIN",
                    message=f"Exit modify failed with unknown outcome; exit order may be live: {exc}",
                )
                break
            if mod_res.uncertain:
                steps_audit.append(
                    {
                        "step": step_idx,
                        "action": "MODIFY_UNCERTAIN",
                        "price": str(current_px),
                        "worst_cap": str(worst_cap),
                        "status": "UNCERTAIN",
                        "broker_order_id": broker_order_id,
                        "message": mod_res.message,
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                res = BrokerOrderResult(
                    accepted=True,
                    uncertain=True,
                    broker_order_id=mod_res.broker_order_id or broker_order_id,
                    status="UNCERTAIN",
                    message=mod_res.message or "Exit modify outcome uncertain; exit order may be live",
                    raw_response=mod_res.raw_response,
                )
                break
            if not mod_res.accepted:
                # Rejected modify != dead exit order (H-01): report the
                # original exit order's live status, never REJECTED.
                try:
                    st_after = await broker.get_order_status(broker_order_id)
                except Exception:  # noqa: BLE001
                    st_after = None
                live_status = _norm(st_after.status) if st_after is not None else "OPEN"
                if st_after is not None and live_status in {"FILLED", "COMPLETE", "EXECUTED"}:
                    current_px = st_after.average_price or current_px
                    res = BrokerOrderResult(
                        accepted=True,
                        uncertain=False,
                        broker_order_id=broker_order_id,
                        status=live_status,
                        message=f"Filled before modify ({live_status})",
                        raw_response=st_after.raw_payload,
                    )
                    steps_audit.append(
                        {
                            "step": step_idx,
                            "action": "POLL_FILLED_ON_MODIFY",
                            "price": str(current_px),
                            "worst_cap": str(worst_cap),
                            "status": live_status,
                            "broker_order_id": broker_order_id,
                            "timestamp_utc": utc_now().isoformat(),
                        }
                    )
                    break
                if st_after is not None and live_status in {"REJECTED", "CANCELLED"}:
                    res = BrokerOrderResult(
                        accepted=False,
                        uncertain=False,
                        broker_order_id=broker_order_id,
                        status=live_status,
                        message=f"Exit order is {live_status} (confirmed by poll after modify rejection)",
                        raw_response=st_after.raw_payload,
                    )
                    steps_audit.append(
                        {
                            "step": step_idx,
                            "action": "POLL_TERMINAL_ON_MODIFY",
                            "price": str(current_px),
                            "worst_cap": str(worst_cap),
                            "status": live_status,
                            "broker_order_id": broker_order_id,
                            "timestamp_utc": utc_now().isoformat(),
                        }
                    )
                    break
                steps_audit.append(
                    {
                        "step": step_idx,
                        "action": "MODIFY_REJECTED_ORDER_LIVE",
                        "price": str(current_px),
                        "worst_cap": str(worst_cap),
                        "status": live_status,
                        "broker_order_id": broker_order_id,
                        "message": mod_res.message,
                        "timestamp_utc": utc_now().isoformat(),
                    }
                )
                res = BrokerOrderResult(
                    accepted=True,
                    uncertain=False,
                    broker_order_id=broker_order_id,
                    status=live_status,
                    message=f"Exit modify rejected ({mod_res.message}); original exit order remains live",
                    raw_response=st_after.raw_payload if st_after is not None else {},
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
            if _norm(res.status) in _TERMINAL_ORDER_STATUSES or res.uncertain or not res.accepted:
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
