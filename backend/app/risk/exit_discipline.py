"""Shared Phase 4 exit discipline evaluators for credit spreads, monthly rolls, and 0DTE flatten."""

from __future__ import annotations

import contextlib
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from app.core.config import get_settings
from app.core.time_utils import NSE_0DTE_FLATTEN, to_ist
from app.greeks.bsm import compute_option_greeks
from app.risk.profit_gates import is_short_vol_strategy


def evaluate_0dte_flatten_due(expiry_date: date | None, now_ist: datetime) -> bool:
    """Phase 4 rule: flatten open 0DTE positions by 15:15 IST."""
    if expiry_date is None or expiry_date != now_ist.date():
        return False
    return now_ist.time() >= NSE_0DTE_FLATTEN


def evaluate_monthly_roll_exit(
    *,
    holding_mode: str | None,
    expiry_date: date | None,
    opened_at_utc: datetime | None,
    now_ist: datetime,
    net_pnl_inr: Decimal,
    net_credit_inr: Decimal,
    roll_dte_days: int | None = None,
) -> str | None:
    """Enforce monthly position roll/exit at <= 21 DTE or >= 50% credit profit."""
    if expiry_date is None:
        return None
    h_mode = (holding_mode or "INTRADAY").strip().upper()
    if h_mode != "SWING":
        return None

    roll_days = int(roll_dte_days if roll_dte_days is not None else get_settings().monthly_roll_dte_days)
    opened_dte = (
        max(0, (expiry_date - to_ist(opened_at_utc).date()).days) if opened_at_utc is not None else 30
    )
    # Only apply 21-DTE roll rule to genuinely longer-dated (>= 25 DTE at entry) monthly positions
    if opened_dte >= 25:
        dte_rem = (expiry_date - now_ist.date()).days
        if dte_rem <= roll_days:
            return "MONTHLY_21DTE_ROLL_EXIT"
    if net_credit_inr > Decimal("0") and net_pnl_inr >= (net_credit_inr * Decimal("0.50")).quantize(Decimal("0.01")):
        return "CREDIT_50PCT_PROFIT_EXIT"
    return None


def compute_basket_net_credit_inr(legs_meta: list[dict[str, Any]]) -> Decimal:
    """Net entry credit in INR across basket legs (>0 means net credit collected)."""
    total = Decimal("0.00")
    for leg in legs_meta:
        qty = int(leg.get("quantity") or 0)
        px = Decimal(str(leg.get("entry_price") or "0.00"))
        side = str(leg.get("side") or "BUY").upper()
        if side == "SELL":
            total += px * Decimal(qty)
        else:
            total -= px * Decimal(qty)
    return total.quantize(Decimal("0.01"))


def evaluate_premium_exit_discipline(
    *,
    strategy_code: str | None,
    legs_meta: list[dict[str, Any]],
    spot_price: Decimal | None,
    net_pnl_inr: Decimal,
    now_ist: datetime,
    is_short_vol_override: bool | None = None,
) -> str | None:
    """Enforce Phase 4 premium exit discipline: 50% credit TP, 2x credit loss, strike touch, delta > 0.30."""
    net_credit = compute_basket_net_credit_inr(legs_meta)
    short_vol = (
        is_short_vol_override
        if is_short_vol_override is not None
        else (
            is_short_vol_strategy(
                strategy_code=strategy_code,
                side=str(legs_meta[0].get("side") or "BUY") if len(legs_meta) == 1 else None,
                is_defined_risk=(len(legs_meta) > 1 or str(legs_meta[0].get("side") or "BUY").upper() == "BUY")
                if legs_meta
                else True,
            )
            or (len(legs_meta) >= 2 and net_credit > Decimal("0"))
        )
    )
    if not short_vol:
        return None

    # 1. 50% of credit take-profit & 2x credit stop-loss (net loss >= 1x credit collected)
    if net_credit > Decimal("0"):
        half_credit = (net_credit * Decimal("0.50")).quantize(Decimal("0.01"))
        if net_pnl_inr >= half_credit:
            return "CREDIT_50PCT_PROFIT_EXIT"
        two_x_loss_floor = -(net_credit * Decimal("1.00")).quantize(Decimal("0.01"))
        if net_pnl_inr <= two_x_loss_floor:
            return "2X_CREDIT_LOSS_EXIT"

    # 2. Short-strike touch & short-leg delta > 0.30 breach checks
    if spot_price is not None and spot_price > Decimal("0"):
        for leg in legs_meta:
            if str(leg.get("side") or "").upper() != "SELL":
                continue
            opt_type = str(leg.get("option_type") or "").upper()
            strike = leg.get("strike_price")
            exp_dt = leg.get("expiry_date")
            cur_px = leg.get("current_price")
            if opt_type not in {"CE", "PE"} or strike is None:
                continue
            k_dec = Decimal(str(strike))
            if k_dec <= Decimal("0"):
                continue
            if (opt_type == "CE" and spot_price >= k_dec) or (opt_type == "PE" and spot_price <= k_dec):
                return "SHORT_STRIKE_TOUCH_EXIT"
            if exp_dt is not None and exp_dt >= now_ist.date():
                with contextlib.suppress(Exception):
                    px_dec = max(Decimal("0.05"), Decimal(str(cur_px or leg.get("entry_price") or "1.00")))
                    greeks = compute_option_greeks(
                        spot_price=spot_price,
                        strike_price=k_dec,
                        expiry_date=exp_dt,
                        option_type=opt_type,
                        market_price=px_dec,
                        as_of_utc=to_ist(now_ist).astimezone(UTC),
                    )
                    if abs(greeks.delta) > Decimal("0.30"):
                        return "SHORT_LEG_DELTA_BREACH_EXIT"
    return None
