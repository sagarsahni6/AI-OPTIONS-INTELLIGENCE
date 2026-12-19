from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class IndianCostModelConfig:
    """Parameterized NSE F&O and Equity statutory fee rates (configurable by effective date)."""

    brokerage_per_order_inr: Decimal = Decimal("20.00")
    stt_sell_option_pct: Decimal = Decimal("0.0015")  # 0.15% on option sell premium (from 1 Apr 2026)
    stt_exercised_option_pct: Decimal = Decimal("0.0015")  # 0.15% of intrinsic value on exercised options
    stt_sell_futures_pct: Decimal = Decimal("0.0002")  # 0.02% on futures sell value
    stt_equity_delivery_pct: Decimal = Decimal("0.0010")  # 0.10% on both sides for CNC delivery
    stt_sell_equity_intraday_pct: Decimal = Decimal("0.00025")  # 0.025% on intraday equity sell
    exchange_txn_option_pct: Decimal = Decimal("0.0003503")  # NSE NFO options 0.03503%
    exchange_txn_futures_pct: Decimal = Decimal("0.0000188")  # NSE NFO futures
    exchange_txn_equity_pct: Decimal = Decimal("0.0000325")  # NSE cash equity
    sebi_turnover_pct: Decimal = Decimal("0.000001")  # ₹10 per crore
    stamp_duty_buy_option_pct: Decimal = Decimal("0.00003")  # 0.003% on buy side
    stamp_duty_buy_futures_pct: Decimal = Decimal("0.00002")  # 0.002% on futures buy side
    stamp_duty_buy_equity_delivery_pct: Decimal = Decimal("0.00015")  # 0.015% on delivery equity buy
    gst_pct: Decimal = Decimal("0.18")  # 18% on brokerage + exchange + SEBI


@dataclass(slots=True)
class TradeChargeBreakdown:
    brokerage_inr: Decimal
    stt_inr: Decimal
    exchange_txn_inr: Decimal
    sebi_fee_inr: Decimal
    stamp_duty_inr: Decimal
    gst_inr: Decimal
    total_charges_inr: Decimal


def calculate_trade_charges(
    *,
    side: str,
    price: Decimal,
    quantity: int,
    asset_class: str = "OPTIONS",
    config: IndianCostModelConfig | None = None,
) -> TradeChargeBreakdown:
    """Compute statutory NSE brokerage, STT, exchange fees, SEBI fee, stamp duty, and GST across asset classes."""
    cfg = config or IndianCostModelConfig()
    turnover = max(Decimal("0.00"), price * Decimal(quantity))
    side_u = side.upper()
    asset_u = asset_class.upper()
    brokerage = cfg.brokerage_per_order_inr

    if asset_u == "FUTURES":
        stt = (turnover * cfg.stt_sell_futures_pct).quantize(Decimal("0.01")) if side_u == "SELL" else Decimal("0.00")
        exch = (turnover * cfg.exchange_txn_futures_pct).quantize(Decimal("0.01"))
        stamp = (
            (turnover * cfg.stamp_duty_buy_futures_pct).quantize(Decimal("0.01"))
            if side_u == "BUY"
            else Decimal("0.00")
        )
    elif asset_u == "EQUITY":
        stt = (turnover * cfg.stt_equity_delivery_pct).quantize(Decimal("0.01"))
        exch = (turnover * cfg.exchange_txn_equity_pct).quantize(Decimal("0.01"))
        stamp = (
            (turnover * cfg.stamp_duty_buy_equity_delivery_pct).quantize(Decimal("0.01"))
            if side_u == "BUY"
            else Decimal("0.00")
        )
    elif asset_u == "EQUITY_INTRADAY":
        stt = (
            (turnover * cfg.stt_sell_equity_intraday_pct).quantize(Decimal("0.01"))
            if side_u == "SELL"
            else Decimal("0.00")
        )
        exch = (turnover * cfg.exchange_txn_equity_pct).quantize(Decimal("0.01"))
        stamp = (
            (turnover * cfg.stamp_duty_buy_option_pct).quantize(Decimal("0.01")) if side_u == "BUY" else Decimal("0.00")
        )
    else:
        stt = (turnover * cfg.stt_sell_option_pct).quantize(Decimal("0.01")) if side_u == "SELL" else Decimal("0.00")
        exch = (turnover * cfg.exchange_txn_option_pct).quantize(Decimal("0.01"))
        stamp = (
            (turnover * cfg.stamp_duty_buy_option_pct).quantize(Decimal("0.01")) if side_u == "BUY" else Decimal("0.00")
        )

    sebi = (turnover * cfg.sebi_turnover_pct).quantize(Decimal("0.01"))
    gst = ((brokerage + exch + sebi) * cfg.gst_pct).quantize(Decimal("0.01"))
    total = (brokerage + stt + exch + sebi + stamp + gst).quantize(Decimal("0.01"))
    return TradeChargeBreakdown(
        brokerage_inr=brokerage,
        stt_inr=stt,
        exchange_txn_inr=exch,
        sebi_fee_inr=sebi,
        stamp_duty_inr=stamp,
        gst_inr=gst,
        total_charges_inr=total,
    )


def calculate_option_trade_charges(
    *,
    side: str,
    price: Decimal,
    quantity: int,
    config: IndianCostModelConfig | None = None,
) -> TradeChargeBreakdown:
    return calculate_trade_charges(
        side=side,
        price=price,
        quantity=quantity,
        asset_class="OPTIONS",
        config=config,
    )


@dataclass(slots=True)
class LegChargeSpec:
    """One leg order for round-trip charge estimation (H1/H2)."""

    side: str  # entry side: BUY or SELL
    entry_price: Decimal
    quantity: int  # total units for this leg order (lots * lot_size)
    exit_price: Decimal | None = None  # expected exit mark; defaults to entry price
    option_type: str | None = None  # CE/PE when known (exercise-STT estimate)
    strike_price: Decimal | None = None
    spot_price: Decimal | None = None
    hold_to_expiry: bool = False


@dataclass(slots=True)
class RoundTripChargeBreakdown:
    entry_charges_inr: Decimal
    exit_charges_inr: Decimal
    exercise_stt_inr: Decimal
    total_charges_inr: Decimal


def calculate_round_trip_charges(
    legs: list[LegChargeSpec],
    *,
    asset_class: str = "OPTIONS",
    config: IndianCostModelConfig | None = None,
) -> RoundTripChargeBreakdown:
    """Round-trip statutory charges summed per leg order (H1 + H2).

    Each leg is charged with its own side/price/quantity — brokerage once
    per leg order, STT only where the side attracts it — for the entry
    order and the expected exit order (opposite side at the expected exit
    mark, defaulting to the entry price when no horizon mark is known).
    Legs held to expiry additionally carry exercise STT on their current
    intrinsic value (long legs only; a lower-bound estimate, since the
    expiry-day intrinsic is not known at entry). The single returned total
    is the figure payoff, EV, max-loss and cost-coverage must all share.
    """
    cfg = config or IndianCostModelConfig()
    entry_total = Decimal("0.00")
    exit_total = Decimal("0.00")
    exercise_total = Decimal("0.00")
    for leg in legs:
        qty = max(0, int(leg.quantity))
        if qty <= 0:
            continue
        entry_side = leg.side.upper()
        exit_side = "SELL" if entry_side == "BUY" else "BUY"
        entry_px = max(Decimal("0.00"), leg.entry_price)
        exit_px = max(Decimal("0.00"), leg.exit_price) if leg.exit_price is not None else entry_px
        entry_total += calculate_trade_charges(
            side=entry_side, price=entry_px, quantity=qty, asset_class=asset_class, config=cfg
        ).total_charges_inr
        exit_total += calculate_trade_charges(
            side=exit_side, price=exit_px, quantity=qty, asset_class=asset_class, config=cfg
        ).total_charges_inr
        if leg.hold_to_expiry and entry_side == "BUY" and asset_class.upper() == "OPTIONS":
            # Conservative expiry-hold bound: a long leg held into settlement
            # pays exercise STT on intrinsic value. It is stacked on the
            # square-off estimate so max-loss budgeting covers the worse of
            # the two exit paths rather than assuming the cheaper one.
            intrinsic = Decimal("0.00")
            if leg.spot_price is not None and leg.strike_price is not None and leg.option_type:
                intrinsic = (
                    max(Decimal("0.00"), leg.spot_price - leg.strike_price)
                    if leg.option_type.upper() == "CE"
                    else max(Decimal("0.00"), leg.strike_price - leg.spot_price)
                )
            exercise_total += calculate_option_exercise_stt(
                intrinsic_value=intrinsic, quantity=qty, config=cfg
            )
    total = (entry_total + exit_total + exercise_total).quantize(Decimal("0.01"))
    return RoundTripChargeBreakdown(
        entry_charges_inr=entry_total.quantize(Decimal("0.01")),
        exit_charges_inr=exit_total.quantize(Decimal("0.01")),
        exercise_stt_inr=exercise_total.quantize(Decimal("0.01")),
        total_charges_inr=total,
    )


def calculate_option_exercise_stt(
    *,
    intrinsic_value: Decimal,
    quantity: int,
    config: IndianCostModelConfig | None = None,
) -> Decimal:
    """Compute 0.15% STT on intrinsic value for exercised ITM options (effective 1 Apr 2026)."""
    cfg = config or IndianCostModelConfig()
    if intrinsic_value <= Decimal("0") or quantity <= 0:
        return Decimal("0.00")
    return (intrinsic_value * Decimal(quantity) * cfg.stt_exercised_option_pct).quantize(Decimal("0.01"))
