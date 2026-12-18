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
