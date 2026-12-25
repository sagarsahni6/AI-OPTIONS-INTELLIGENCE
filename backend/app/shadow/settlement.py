"""Counterfactual settlement for shadow-ledger candidates.

Settles a recorded candidate against a path of market snapshots using the
same managed-exit rules as live trading:

* short-vol baskets — ``risk.exit_discipline.evaluate_premium_exit_discipline``
  (50%-credit TP, 2x-credit stop, strike touch) plus a point-in-time
  delta-0.30 breach check via ``greeks.bsm.compute_option_greeks``;
* single-leg / debit baskets — the candidate's own stop/target prices;
* time discipline — max holding minutes, intraday 15:30 square-off, 0DTE
  15:15 flatten, monthly 21-DTE roll;
* expiry — intrinsic settlement with exercise STT on exercised long legs.

Fills are at bid/ask plus configurable slippage, with the full Indian cost
model (brokerage, STT, exchange, SEBI, stamp, GST) from
``backtesting.charges``. Capital-infeasible candidates settle at 1 lot so
their counterfactual R-multiple is comparable.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.backtesting.charges import (
    IndianCostModelConfig,
    calculate_option_exercise_stt,
    calculate_option_trade_charges,
)
from app.core.time_utils import NSE_INTRADAY_SQUAREOFF, to_ist
from app.greeks.bsm import compute_option_greeks
from app.risk.exit_discipline import (
    compute_basket_net_credit_inr,
    evaluate_0dte_flatten_due,
    evaluate_monthly_roll_exit,
    evaluate_premium_exit_discipline,
)
from app.risk.profit_gates import is_short_vol_strategy

DEFAULT_SLIPPAGE_BPS = Decimal("15.0")

# Exit reason used when a candidate cannot be settled honestly (e.g. no
# expiry-day settlement spot was observed). The service maps this to the
# EXPIRED_NO_DATA ledger status and records no PnL.
EXPIRED_NO_DATA_REASON = "EXPIRED_NO_DATA"

# An expiry-day spot qualifies as the settlement reference only when it was
# observed at/after this IST time on the expiry date (H1).
EXPIRY_SETTLEMENT_SPOT_CUTOFF_IST = time(15, 15)

_TICK = Decimal("0.05")


def tick_round(price: Decimal) -> Decimal:
    """Round to the nearest valid 5-paise NSE option tick (L1).

    ``Decimal.quantize(Decimal("0.05"))`` only rounds to paise (exponent -2);
    a true tick rounding divides by the tick, rounds to whole ticks, and
    multiplies back.
    """
    ticks = (price / _TICK).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return (ticks * _TICK).quantize(Decimal("0.01"))


@dataclass(slots=True)
class SettlementResult:
    exit_reason: str
    exit_ts: datetime
    gross_pnl_inr: Decimal
    charges_inr: Decimal
    slippage_inr: Decimal
    net_pnl_inr: Decimal
    r_multiple: Decimal | None
    lots_settled: int
    exit_marks: dict[str, str]
    entry_marks: dict[str, str] | None = None


def _dec(val: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(val))
    except Exception:
        return Decimal(default)


def _leg_qty(leg: dict[str, Any], lots_settled: int) -> int:
    lot_size = int(leg.get("lot_size") or 0)
    leg_lots = max(1, int(leg.get("lots") or 1))
    return lot_size * leg_lots * lots_settled


def _entry_fill(leg: dict[str, Any], slippage_bps: Decimal) -> tuple[Decimal, Decimal]:
    """Executable entry price + slippage points (entry_price is already the traded side)."""
    side = str(leg.get("side") or "BUY").upper()
    if side == "BUY" and leg.get("ask_price") is not None:
        base = _dec(leg["ask_price"])
    elif side == "SELL" and leg.get("bid_price") is not None:
        base = _dec(leg["bid_price"])
    else:
        base = _dec(leg.get("entry_price"))
    slip_raw = base * slippage_bps / Decimal("10000")
    if side == "BUY":
        exec_px = tick_round(base + slip_raw)
    else:
        exec_px = max(_TICK, tick_round(base - slip_raw))
    return exec_px, abs(exec_px - base)


def _intrinsic(leg: dict[str, Any], spot: Decimal) -> Decimal:
    strike = _dec(leg.get("strike_price"))
    opt_type = str(leg.get("option_type") or "").upper()
    if opt_type == "CE":
        return max(Decimal("0.00"), spot - strike)
    if opt_type == "PE":
        return max(Decimal("0.00"), strike - spot)
    # Non-option legs never reach here (settle_candidate rejects them, C2);
    # return zero rather than silently pricing them as puts.
    return Decimal("0.00")


def settle_candidate(
    *,
    legs: list[dict[str, Any]],
    entry_ts: datetime,
    price_path: list[dict[str, Any]],
    strategy_code: str,
    holding_mode: str = "INTRADAY",
    stop_loss_price: Decimal | None = None,
    target_price: Decimal | None = None,
    max_loss_per_lot_inr: Decimal | None = None,
    suggested_lots: int = 1,
    max_holding_minutes: int | None = None,
    slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS,
    cost_config: IndianCostModelConfig | None = None,
) -> SettlementResult | None:
    """Settle one candidate over a snapshot path; None while still open.

    Each snapshot: ``{"ts": datetime, "spot": Decimal|None,
    "marks": {trading_symbol: (bid, ask)}}``.
    """
    if not legs:
        return None
    # C2: this settler prices option baskets only. Futures/equity legs must
    # never settle through option intrinsic/charges (a long future was
    # settling as a deep-ITM put). Reject -> stays OPEN -> age-expired by the
    # service as EXPIRED_NO_DATA rather than poisoning the ledger.
    if any(str(leg.get("option_type") or "").upper() not in {"CE", "PE"} for leg in legs):
        return None
    # SQLite returns naive datetimes for tz-aware columns; normalize once.
    entry_ts = entry_ts if entry_ts.tzinfo is not None else entry_ts.replace(tzinfo=UTC)
    cfg = cost_config or IndianCostModelConfig()
    lots_settled = max(1, int(suggested_lots or 1))
    entry_fills: list[Decimal] = []
    entry_charges = Decimal("0.00")
    entry_slip_inr = Decimal("0.00")
    for leg in legs:
        fill, slip_pts = _entry_fill(leg, slippage_bps)
        entry_fills.append(fill)
        qty = _leg_qty(leg, lots_settled)
        entry_charges += calculate_option_trade_charges(
            side=str(leg.get("side") or "BUY").upper(), price=fill, quantity=qty, config=cfg
        ).total_charges_inr
        entry_slip_inr += slip_pts * Decimal(qty)
    legs_meta = [
        {
            "side": str(leg.get("side") or "BUY").upper(),
            "option_type": str(leg.get("option_type") or "").upper(),
            "strike_price": _dec(leg.get("strike_price")),
            "expiry_date": None,  # delta handled below with point-in-time TTE
            "quantity": _leg_qty(leg, lots_settled),
            "entry_price": entry_fills[idx],
            "current_price": entry_fills[idx],
        }
        for idx, leg in enumerate(legs)
    ]
    net_credit = compute_basket_net_credit_inr(legs_meta)
    short_vol = is_short_vol_strategy(strategy_code=strategy_code) or net_credit > Decimal("0")
    expiries = [
        date.fromisoformat(str(leg["expiry_date"])[:10])
        for leg in legs
        if leg.get("expiry_date")
    ]
    nearest_expiry = min(expiries) if expiries else None
    qty0 = Decimal(_leg_qty(legs[0], lots_settled)) if legs else Decimal("1")

    def _finalize(
        reason: str,
        ts: datetime,
        exit_prices: list[Decimal],
        *,
        expiry_settlement: bool = False,
    ) -> SettlementResult:
        gross = Decimal("0.00")
        exit_charges = Decimal("0.00")
        exit_slip_inr = Decimal("0.00")
        marks: dict[str, str] = {}
        for idx, leg in enumerate(legs):
            qty = _leg_qty(leg, lots_settled)
            side = str(leg.get("side") or "BUY").upper()
            raw = exit_prices[idx]
            if expiry_settlement:
                exec_px = raw
                if side == "BUY" and exec_px > Decimal("0"):
                    exit_charges += calculate_option_exercise_stt(
                        intrinsic_value=exec_px, quantity=qty, config=cfg
                    )
            else:
                slip_raw = raw * slippage_bps / Decimal("10000")
                exec_px = (
                    max(_TICK, tick_round(raw - slip_raw)) if side == "BUY" else tick_round(raw + slip_raw)
                )
                slip_pts = abs(exec_px - raw)
                exit_slip_inr += slip_pts * Decimal(qty)
                exit_charges += calculate_option_trade_charges(
                    side="SELL" if side == "BUY" else "BUY", price=exec_px, quantity=qty, config=cfg
                ).total_charges_inr
            gross += (
                (exec_px - entry_fills[idx]) if side == "BUY" else (entry_fills[idx] - exec_px)
            ) * Decimal(qty)
            marks[str(leg.get("trading_symbol") or idx)] = str(exec_px)
        total_charges = (entry_charges + exit_charges).quantize(Decimal("0.01"))
        net = (gross - total_charges).quantize(Decimal("0.01"))
        r_mult: Decimal | None = None
        if max_loss_per_lot_inr is not None and max_loss_per_lot_inr > Decimal("0"):
            r_mult = (net / (max_loss_per_lot_inr * Decimal(lots_settled))).quantize(Decimal("0.0001"))
        return SettlementResult(
            exit_reason=reason,
            exit_ts=ts,
            gross_pnl_inr=gross.quantize(Decimal("0.01")),
            charges_inr=total_charges,
            slippage_inr=(entry_slip_inr + exit_slip_inr).quantize(Decimal("0.01")),
            net_pnl_inr=net,
            r_multiple=r_mult,
            lots_settled=lots_settled,
            exit_marks=marks,
            entry_marks={
                str(leg.get("trading_symbol") or idx): str(entry_fills[idx])
                for idx, leg in enumerate(legs)
            },
        )

    def _expired_no_data(ts: datetime) -> SettlementResult:
        return SettlementResult(
            exit_reason=EXPIRED_NO_DATA_REASON,
            exit_ts=ts,
            gross_pnl_inr=Decimal("0.00"),
            charges_inr=Decimal("0.00"),
            slippage_inr=Decimal("0.00"),
            net_pnl_inr=Decimal("0.00"),
            r_multiple=None,
            lots_settled=lots_settled,
            exit_marks={},
        )

    # H1: expiry intrinsic settles at the last spot observed ON the expiry
    # date at/after 15:15 IST. A later day's spot is never borrowed: without
    # a qualifying expiry-day observation the candidate is EXPIRED_NO_DATA.
    last_expiry_spot: Decimal | None = None
    last_expiry_spot_ts: datetime | None = None

    for snap in price_path:
        ts = snap.get("ts")
        if not isinstance(ts, datetime):
            continue
        # SQLite returns naive datetimes for tz-aware columns; normalize so
        # comparisons never mix naive and aware values.
        ts = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
        if ts <= entry_ts:
            continue
        ts_ist = to_ist(ts)
        spot = snap.get("spot")
        spot_dec = _dec(spot) if spot is not None else None
        marks: dict[str, Any] = snap.get("marks") or {}

        if nearest_expiry is not None:
            snap_day = ts_ist.date()
            if (
                snap_day == nearest_expiry
                and ts_ist.time() >= EXPIRY_SETTLEMENT_SPOT_CUTOFF_IST
                and spot_dec is not None
                and spot_dec > Decimal("0")
            ):
                last_expiry_spot = spot_dec
                last_expiry_spot_ts = ts
            expiry_due = snap_day > nearest_expiry or (
                snap_day == nearest_expiry and ts_ist.time() >= NSE_INTRADAY_SQUAREOFF
            )
            if expiry_due:
                if last_expiry_spot is not None and last_expiry_spot_ts is not None:
                    return _finalize(
                        "EXPIRY_SETTLEMENT",
                        last_expiry_spot_ts,
                        [_intrinsic(leg, last_expiry_spot) for leg in legs],
                        expiry_settlement=True,
                    )
                if snap_day > nearest_expiry:
                    # Expiry day is fully past and no qualifying settlement
                    # spot was observed on it — never settle on a later
                    # day's spot.
                    return _expired_no_data(ts)
                continue

        exit_marks: list[Decimal] = []
        mtm = Decimal("0.00")
        complete = True
        for idx, leg in enumerate(legs):
            sym = str(leg.get("trading_symbol") or "")
            mark = marks.get(sym)
            if mark is None:
                complete = False
                break
            bid, ask = _dec(mark[0]), _dec(mark[1])
            side = str(leg.get("side") or "BUY").upper()
            px = bid if side == "BUY" else ask
            exit_marks.append(px)
            legs_meta[idx]["current_price"] = px
            qty_dec = Decimal(_leg_qty(leg, lots_settled))
            mtm += ((px - entry_fills[idx]) if side == "BUY" else (entry_fills[idx] - px)) * qty_dec
        if not complete:
            continue
        net_mtm = (mtm - entry_charges).quantize(Decimal("0.01"))

        if short_vol:
            reason = evaluate_premium_exit_discipline(
                strategy_code=strategy_code,
                legs_meta=legs_meta,
                spot_price=spot_dec,
                net_pnl_inr=net_mtm,
                now_ist=ts_ist,
                is_short_vol_override=True,
            )
            if reason:
                return _finalize(reason, ts, exit_marks)
            if spot_dec is not None and spot_dec > Decimal("0"):
                for idx, leg in enumerate(legs):
                    if str(leg.get("side") or "").upper() != "SELL":
                        continue
                    opt_type = str(leg.get("option_type") or "").upper()
                    if opt_type not in {"CE", "PE"} or not leg.get("expiry_date"):
                        continue
                    greeks = compute_option_greeks(
                        spot_price=spot_dec,
                        strike_price=_dec(leg.get("strike_price")),
                        expiry_date=date.fromisoformat(str(leg["expiry_date"])[:10]),
                        option_type=opt_type,
                        market_price=max(Decimal("0.05"), exit_marks[idx]),
                        as_of_utc=ts,
                    )
                    if abs(greeks.delta) > Decimal("0.30"):
                        return _finalize("SHORT_LEG_DELTA_BREACH_EXIT", ts, exit_marks)
            roll_reason = evaluate_monthly_roll_exit(
                holding_mode=holding_mode,
                expiry_date=nearest_expiry,
                opened_at_utc=entry_ts,
                now_ist=ts_ist,
                net_pnl_inr=net_mtm,
                net_credit_inr=net_credit,
            )
            if roll_reason:
                return _finalize(roll_reason, ts, exit_marks)
        elif len(legs) == 1:
            side = str(legs[0].get("side") or "BUY").upper()
            px = exit_marks[0]
            if side == "BUY":
                if stop_loss_price is not None and px <= stop_loss_price:
                    return _finalize("STOP_LOSS", ts, exit_marks)
                if target_price is not None and px >= target_price:
                    return _finalize("TARGET_HIT", ts, exit_marks)
            else:
                if stop_loss_price is not None and px >= stop_loss_price:
                    return _finalize("STOP_LOSS", ts, exit_marks)
                if target_price is not None and px <= target_price:
                    return _finalize("TARGET_HIT", ts, exit_marks)
        else:
            net_debit_inr = sum(
                (
                    (
                        entry_fills[idx] * Decimal(_leg_qty(leg, lots_settled))
                        if str(leg.get("side") or "BUY").upper() == "BUY"
                        else -entry_fills[idx] * Decimal(_leg_qty(leg, lots_settled))
                    )
                    for idx, leg in enumerate(legs)
                ),
                Decimal("0.00"),
            )
            basket_px = tick_round((mtm + net_debit_inr) / qty0)
            if stop_loss_price is not None and basket_px <= stop_loss_price:
                return _finalize("STOP_LOSS", ts, exit_marks)
            if target_price is not None and basket_px >= target_price:
                return _finalize("TARGET_HIT", ts, exit_marks)

        if evaluate_0dte_flatten_due(nearest_expiry, ts_ist):
            return _finalize("ZERO_DTE_FLATTEN", ts, exit_marks)
        if max_holding_minutes is not None and (ts - entry_ts).total_seconds() / 60.0 >= max_holding_minutes:
            return _finalize("TIME_STOP", ts, exit_marks)
        if holding_mode.upper() != "SWING" and ts_ist.time() >= NSE_INTRADAY_SQUAREOFF:
            return _finalize("EOD_SQUAREOFF", ts, exit_marks)
    return None
