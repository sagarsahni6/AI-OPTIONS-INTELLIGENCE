"""Margin helpers including SEBI/NSE expiry-day +2% ELM on short index options."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from app.brokers.base import MarginLegRequest
from app.core.time_utils import IST, utc_now

INDEX_OPTION_UNDERLYINGS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"}
EXPIRY_DAY_ELM_RATE = Decimal("0.02")  # +2% Extraordinary Loss Margin on expiry-day short index options


def _infer_underlying(leg: MarginLegRequest) -> str:
    if leg.underlying_name:
        return leg.underlying_name.upper()
    sym = leg.trading_symbol.upper()
    for name in sorted(INDEX_OPTION_UNDERLYINGS, key=len, reverse=True):
        if sym.startswith(name):
            return name
    return ""


def _is_option_leg(leg: MarginLegRequest) -> bool:
    if leg.option_type and leg.option_type.upper() in {"CE", "PE"}:
        return True
    sym = leg.trading_symbol.upper()
    return sym.endswith("CE") or sym.endswith("PE")


def compute_expiry_day_elm_inr(
    legs: Sequence[MarginLegRequest],
    *,
    today_ist: date | None = None,
) -> Decimal:
    """Compute additional +2% ELM exposure margin for short index options on expiry day."""
    ref_day = today_ist or utc_now().astimezone(IST).date()
    elm_total = Decimal("0.00")
    for leg in legs:
        if leg.side.upper() != "SELL":
            continue
        if leg.expiry_date is None or leg.expiry_date != ref_day:
            continue
        if not _is_option_leg(leg):
            continue
        if _infer_underlying(leg) not in INDEX_OPTION_UNDERLYINGS:
            continue
        contract_value_ref = max(
            leg.spot_price or Decimal("0.00"),
            leg.strike_price or Decimal("0.00"),
            leg.price,
        )
        elm_total += (contract_value_ref * Decimal(leg.quantity) * EXPIRY_DAY_ELM_RATE).quantize(Decimal("0.01"))
    return elm_total.quantize(Decimal("0.01"))
