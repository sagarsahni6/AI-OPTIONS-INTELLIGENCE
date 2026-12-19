"""Condor/defined-risk-strangle adjustment decisions (shadow-first).

Roll the untested side toward spot when the tested short leg's delta reaches
the trigger (default 0.25, before the 0.30 exit breach), at most once per
position, and only when the roll improves credit by at least the configured
share of original credit without increasing max loss beyond the original
structure. Execution is gated by settings.condor_adjustment_enabled
(default off) so the rule can be shadow-tested against plain exits first.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.brokers.base import BrokerAdapter
from app.core.config import get_settings
from app.greeks.bsm import compute_option_greeks
from app.models.market import Instrument


@dataclass(slots=True)
class AdjustmentDecision:
    should_roll: bool
    reason: str
    tested_side: str | None = None
    untested_side: str | None = None
    tested_short_delta: Decimal | None = None
    roll_credit_inr: Decimal | None = None
    post_roll_max_loss_inr: Decimal | None = None
    original_max_loss_inr: Decimal | None = None


def _leg_delta(leg: dict[str, Any], spot_price: Decimal) -> Decimal | None:
    raw_delta = leg.get("delta")
    if raw_delta is not None:
        with contextlib.suppress(Exception):
            return abs(Decimal(str(raw_delta)))
    strike = leg.get("strike_price")
    exp_dt = leg.get("expiry_date")
    opt_type = str(leg.get("option_type") or "").upper()
    if strike is None or exp_dt is None or opt_type not in {"CE", "PE"}:
        return None
    with contextlib.suppress(Exception):
        px = max(Decimal("0.05"), Decimal(str(leg.get("current_price") or leg.get("entry_price") or "1.00")))
        greeks = compute_option_greeks(
            spot_price=spot_price,
            strike_price=Decimal(str(strike)),
            expiry_date=exp_dt,
            option_type=opt_type,
            market_price=px,
        )
        return abs(greeks.delta)
    return None


def evaluate_condor_adjustment(
    *,
    legs_meta: list[dict[str, Any]],
    spot_price: Decimal | None,
    original_credit_inr: Decimal,
    original_max_loss_inr: Decimal,
    roll_candidate: dict[str, Any] | None,
    already_rolled: bool = False,
    trigger_delta: Decimal | None = None,
    min_roll_credit_pct: Decimal | None = None,
) -> AdjustmentDecision:
    """Decide whether to roll the untested side of a 4-leg credit structure.

    ``roll_candidate`` describes the replacement untested spread one strike
    step toward spot: new_short_strike, new_short_premium, new_long_strike,
    new_long_premium (per share). Guards: single roll per position, roll
    credit >= min_roll_credit_pct of original credit, post-roll max loss
    (net of the realized close of the old untested spread) must not exceed
    the original max loss.
    """
    settings = get_settings()
    trigger = trigger_delta if trigger_delta is not None else settings.condor_adjustment_trigger_delta
    min_credit_pct = (
        min_roll_credit_pct if min_roll_credit_pct is not None else settings.condor_adjustment_min_roll_credit_pct
    )
    base = AdjustmentDecision(
        should_roll=False,
        reason="NO_TRIGGER",
        original_max_loss_inr=original_max_loss_inr,
    )
    if already_rolled:
        base.reason = "ALREADY_ROLLED_ONCE"
        return base
    if spot_price is None or spot_price <= Decimal("0") or len(legs_meta) != 4:
        base.reason = "NOT_A_4LEG_STRUCTURE"
        return base

    shorts: dict[str, dict[str, Any]] = {}
    longs: dict[str, dict[str, Any]] = {}
    for leg in legs_meta:
        opt = str(leg.get("option_type") or "").upper()
        if opt not in {"CE", "PE"}:
            base.reason = "NOT_A_4LEG_STRUCTURE"
            return base
        if str(leg.get("side") or "").upper() == "SELL":
            shorts[opt] = leg
        else:
            longs[opt] = leg
    if set(shorts) != {"CE", "PE"} or set(longs) != {"CE", "PE"}:
        base.reason = "NOT_A_4LEG_STRUCTURE"
        return base

    deltas = {opt: _leg_delta(leg, spot_price) for opt, leg in shorts.items()}
    if any(d is None for d in deltas.values()):
        base.reason = "DELTA_UNAVAILABLE"
        return base
    tested_side = max(deltas, key=lambda opt: deltas[opt] or Decimal("0"))
    tested_delta = deltas[tested_side] or Decimal("0")
    base.tested_side = tested_side
    base.untested_side = "PE" if tested_side == "CE" else "CE"
    base.tested_short_delta = tested_delta
    if tested_delta < trigger:
        base.reason = "TESTED_DELTA_BELOW_TRIGGER"
        return base

    if not roll_candidate:
        base.reason = "NO_ROLL_CANDIDATE"
        return base
    untested = base.untested_side
    old_short = shorts[untested]
    old_long = longs[untested]
    qty = Decimal(int(old_short.get("quantity") or 0))
    if qty <= 0:
        base.reason = "NO_ROLL_CANDIDATE"
        return base
    new_short_prem = Decimal(str(roll_candidate["new_short_premium"]))
    new_long_prem = Decimal(str(roll_candidate["new_long_premium"]))
    old_short_cur = Decimal(str(old_short.get("current_price") or old_short.get("entry_price") or "0"))
    old_long_cur = Decimal(str(old_long.get("current_price") or old_long.get("entry_price") or "0"))
    old_short_entry = Decimal(str(old_short.get("entry_price") or "0"))
    old_long_entry = Decimal(str(old_long.get("entry_price") or "0"))

    # Net credit collected by closing the old untested spread and opening the new one.
    roll_credit = ((new_short_prem - new_long_prem) - (old_short_cur - old_long_cur)) * qty
    roll_credit = roll_credit.quantize(Decimal("0.01"))
    base.roll_credit_inr = roll_credit
    min_roll_credit = (original_credit_inr * min_credit_pct / Decimal("100")).quantize(Decimal("0.01"))
    if roll_credit < min_roll_credit:
        base.reason = "ROLL_CREDIT_BELOW_MINIMUM"
        return base

    realized_close_pnl = ((old_short_entry - old_short_cur) + (old_long_cur - old_long_entry)) * qty
    tested = base.tested_side
    post_legs = [
        OptionLegSpec(
            option_type=tested,
            side="SELL",
            strike=Decimal(str(shorts[tested]["strike_price"])),
            premium=Decimal(str(shorts[tested].get("entry_price") or "0")),
            quantity=int(shorts[tested].get("quantity") or 0),
        ),
        OptionLegSpec(
            option_type=tested,
            side="BUY",
            strike=Decimal(str(longs[tested]["strike_price"])),
            premium=Decimal(str(longs[tested].get("entry_price") or "0")),
            quantity=int(longs[tested].get("quantity") or 0),
        ),
        OptionLegSpec(
            option_type=untested,
            side="SELL",
            strike=Decimal(str(roll_candidate["new_short_strike"])),
            premium=new_short_prem,
            quantity=int(qty),
        ),
        OptionLegSpec(
            option_type=untested,
            side="BUY",
            strike=Decimal(str(roll_candidate["new_long_strike"])),
            premium=new_long_prem,
            quantity=int(qty),
        ),
    ]
    post_summary = analyze_strategy_payoff(post_legs)
    if post_summary.max_loss_inr is None:
        base.reason = "POST_ROLL_UNDEFINED_RISK"
        return base
    post_max_loss = (post_summary.max_loss_inr - realized_close_pnl).quantize(Decimal("0.01"))
    base.post_roll_max_loss_inr = post_max_loss
    if post_max_loss > original_max_loss_inr:
        base.reason = "POST_ROLL_MAX_LOSS_EXCEEDS_ORIGINAL"
        return base

    base.should_roll = True
    base.reason = "ROLL_UNTESTED_SIDE"
    return base


async def build_untested_roll_candidate(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    underlying_name: str,
    expiry_date: Any,
    untested_side: str,
    old_short_strike: Decimal,
    old_long_strike: Decimal,
) -> dict[str, Any] | None:
    """Candidate replacement spread one strike step toward spot on the untested side."""
    ladder = list(
        (
            await db.scalars(
                select(Instrument)
                .where(
                    Instrument.underlying_name == underlying_name.strip().upper(),
                    Instrument.expiry_date == expiry_date,
                    Instrument.option_type == untested_side,
                    Instrument.is_active.is_(True),
                    Instrument.strike_price.is_not(None),
                )
                .order_by(Instrument.strike_price.asc())
            )
        ).all()
    )
    strikes = [row.strike_price for row in ladder if row.strike_price is not None]
    if old_short_strike not in strikes or old_long_strike not in strikes:
        return None
    direction = 1 if untested_side == "PE" else -1
    new_short_idx = strikes.index(old_short_strike) + direction
    new_long_idx = strikes.index(old_long_strike) + direction
    if not (0 <= new_short_idx < len(strikes) and 0 <= new_long_idx < len(strikes)):
        return None
    new_short = ladder[new_short_idx]
    new_long = ladder[new_long_idx]
    try:
        q_short = await broker.get_quote(new_short.exchange, new_short.token, new_short.trading_symbol)
        q_long = await broker.get_quote(new_long.exchange, new_long.token, new_long.trading_symbol)
    except Exception:
        return None
    return {
        "new_short_strike": new_short.strike_price,
        "new_short_premium": q_short.bid_price or q_short.ltp,
        "new_long_strike": new_long.strike_price,
        "new_long_premium": q_long.ask_price or q_long.ltp,
    }
