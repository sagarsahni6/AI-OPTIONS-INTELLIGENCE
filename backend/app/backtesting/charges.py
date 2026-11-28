from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class IndianCostModelConfig:
    """Parameterized NSE F&O statutory fee rates (configurable by effective date)."""

    brokerage_per_order_inr: Decimal = Decimal("20.00")
    stt_sell_option_pct: Decimal = Decimal("0.0010")  # 0.10% on option sell premium
    exchange_txn_option_pct: Decimal = Decimal("0.0003503")  # NSE NFO options 0.03503%
    sebi_turnover_pct: Decimal = Decimal("0.000001")  # ₹10 per crore
    stamp_duty_buy_pct: Decimal = Decimal("0.00003")  # 0.003% on buy side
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


def calculate_option_trade_charges(
    *,
    side: str,
    price: Decimal,
    quantity: int,
    config: IndianCostModelConfig | None = None,
) -> TradeChargeBreakdown:
    cfg = config or IndianCostModelConfig()
    turnover = max(Decimal("0.00"), price * Decimal(quantity))
    brokerage = cfg.brokerage_per_order_inr
    stt = (turnover * cfg.stt_sell_option_pct).quantize(Decimal("0.01")) if side.upper() == "SELL" else Decimal("0.00")
    exch = (turnover * cfg.exchange_txn_option_pct).quantize(Decimal("0.01"))
    sebi = (turnover * cfg.sebi_turnover_pct).quantize(Decimal("0.01"))
    stamp = (turnover * cfg.stamp_duty_buy_pct).quantize(Decimal("0.01")) if side.upper() == "BUY" else Decimal("0.00")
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
