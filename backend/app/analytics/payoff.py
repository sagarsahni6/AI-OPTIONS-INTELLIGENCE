from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(slots=True)
class OptionLegSpec:
    option_type: str  # CE or PE
    side: str  # BUY or SELL
    strike: Decimal
    premium: Decimal
    quantity: int  # Total units (lots * lot_size)


@dataclass(slots=True)
class PayoffSummary:
    net_debit_or_credit_inr: Decimal  # +ve = debit paid, -ve = credit received
    max_profit_inr: Decimal | None  # None = theoretically unlimited
    max_loss_inr: Decimal | None  # None = theoretically unlimited (naked short!)
    is_defined_risk: bool
    breakevens: list[Decimal]
    reward_to_risk: Decimal | None


def analyze_strategy_payoff(
    legs: list[OptionLegSpec], estimated_charges_inr: Decimal = Decimal("0.00")
) -> PayoffSummary:
    """Compute exact expiry payoff vertices, max loss, max profit, and breakevens."""
    if not legs:
        raise ValueError("At least one leg is required for payoff calculation")

    net_premium_inr = Decimal("0.00")
    net_call_delta_inf = 0
    net_put_delta_zero = 0

    for leg in legs:
        qty = Decimal(leg.quantity)
        if leg.side.upper() == "BUY":
            net_premium_inr += leg.premium * qty
            if leg.option_type.upper() == "CE":
                net_call_delta_inf += leg.quantity
            else:
                net_put_delta_zero += leg.quantity
        else:
            net_premium_inr -= leg.premium * qty
            if leg.option_type.upper() == "CE":
                net_call_delta_inf -= leg.quantity
            else:
                net_put_delta_zero -= leg.quantity

    # Upside unlimited risk if net short calls; downside severe/uncapped risk if net short puts without hedge
    unlimited_upside_loss = net_call_delta_inf < 0
    uncapped_downside_short_put = net_put_delta_zero < 0
    unlimited_upside_profit = net_call_delta_inf > 0

    strikes = sorted({leg.strike for leg in legs})
    min_k = min(strikes)
    max_k = max(strikes)
    sample_points = sorted(
        {
            Decimal("0.00"),
            max(Decimal("0.00"), min_k - Decimal("1000")),
            *strikes,
            max_k + Decimal("1000"),
        }
    )

    def payoff_at(spot: Decimal) -> Decimal:
        pnl = -net_premium_inr - estimated_charges_inr
        for leg in legs:
            intrinsic = (
                max(Decimal("0"), spot - leg.strike)
                if leg.option_type.upper() == "CE"
                else max(Decimal("0"), leg.strike - spot)
            )
            qty = Decimal(leg.quantity)
            if leg.side.upper() == "BUY":
                pnl += intrinsic * qty
            else:
                pnl -= intrinsic * qty
        return pnl.quantize(Decimal("0.01"))

    pnls = [(pt, payoff_at(pt)) for pt in sample_points]

    # Exact linear interpolation for breakeven crossings between consecutive sample points
    breakevens: list[Decimal] = []
    for i in range(len(pnls) - 1):
        s1, p1 = pnls[i]
        s2, p2 = pnls[i + 1]
        if p1 == Decimal("0"):
            breakevens.append(s1.quantize(Decimal("0.01")))
        elif (p1 < 0 < p2) or (p1 > 0 > p2):
            ratio = abs(p1) / (abs(p1) + abs(p2))
            be = (s1 + (s2 - s1) * ratio).quantize(Decimal("0.01"))
            breakevens.append(be)

    # Also check upside ray beyond max_k + 1000 if unlimited profit/loss
    last_s, last_p = pnls[-1]
    if net_call_delta_inf != 0:
        slope = Decimal(net_call_delta_inf)
        if (last_p < 0 and slope > 0) or (last_p > 0 and slope < 0):
            be_ray = (last_s - last_p / slope).quantize(Decimal("0.01"))
            if be_ray > last_s:
                breakevens.append(be_ray)

    min_pnl = min(p for _, p in pnls)
    max_pnl = max(p for _, p in pnls)

    max_loss_inr = None if (unlimited_upside_loss or uncapped_downside_short_put) else max(Decimal("0.00"), -min_pnl)
    max_profit_inr = None if unlimited_upside_profit else max(Decimal("0.00"), max_pnl)
    is_defined_risk = (not unlimited_upside_loss) and (not uncapped_downside_short_put)

    rr: Decimal | None = None
    if max_loss_inr is not None and max_loss_inr > Decimal("0") and max_profit_inr is not None:
        rr = (max_profit_inr / max_loss_inr).quantize(Decimal("0.01"))

    return PayoffSummary(
        net_debit_or_credit_inr=net_premium_inr.quantize(Decimal("0.01")),
        max_profit_inr=max_profit_inr,
        max_loss_inr=max_loss_inr,
        is_defined_risk=is_defined_risk,
        breakevens=sorted(set(breakevens)),
        reward_to_risk=rr,
    )
