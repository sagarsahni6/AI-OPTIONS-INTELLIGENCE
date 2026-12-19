from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(slots=True)
class PositionSizingResult:
    lots: int
    quantity: int
    max_permitted_loss_inr: Decimal
    risk_per_lot_inr: Decimal
    total_max_loss_inr: Decimal
    capped_by_freeze: bool
    reason: str
    # H7 transparency: the stop-based risk and the premium-at-risk the
    # sizing actually gates on (long options can lose the full premium
    # through a gap/IV crush even when the stop is far tighter).
    stop_risk_per_lot_inr: Decimal = Decimal("0.00")
    premium_at_risk_per_lot_inr: Decimal = Decimal("0.00")


def calculate_long_option_size(
    *,
    capital_inr: Decimal,
    risk_pct: Decimal,
    entry_price: Decimal,
    stop_loss_price: Decimal,
    lot_size: int,
    freeze_quantity: int | None = None,
    estimated_charges_per_lot: Decimal = Decimal("0.00"),
    is_0dte: bool = False,
    apply_premium_floor: bool = True,
) -> PositionSizingResult:
    """FLOOR sizing for long options on premium-at-risk (H7).

    Quantity = FLOOR(Max permitted trade loss / Premium-at-risk per lot)
    * Lot size, where premium-at-risk = entry premium * lot size +
    round-trip charges. Sizing on stop distance alone assumes the stop
    always fills; a gap through the stop, IV crush or illiquid exit can
    lose the full premium (4-7x the stop-based budget at typical 14-25%
    stops). Both figures are reported; sizing and max-loss gating use
    premium-at-risk.
    """
    max_loss_budget = (capital_inr * risk_pct / Decimal("100")).quantize(Decimal("0.01"))
    stop_distance = entry_price - stop_loss_price

    if stop_distance <= Decimal("0") or lot_size <= 0 or entry_price <= Decimal("0"):
        return PositionSizingResult(
            lots=0,
            quantity=0,
            max_permitted_loss_inr=max_loss_budget,
            risk_per_lot_inr=Decimal("0.00"),
            total_max_loss_inr=Decimal("0.00"),
            capped_by_freeze=False,
            reason="INVALID_STOP_DISTANCE_OR_LOT_SIZE",
        )

    stop_risk_per_lot = (stop_distance * Decimal(lot_size) + estimated_charges_per_lot).quantize(Decimal("0.01"))
    premium_at_risk_per_lot = (entry_price * Decimal(lot_size) + estimated_charges_per_lot).quantize(
        Decimal("0.01")
    )
    risk_per_lot = stop_risk_per_lot
    if apply_premium_floor:
        # H7/M-08: a client-chosen tight stop must not inflate size; long
        # options can gap through stops and lose the full premium. Size on
        # premium-at-risk whenever the floor applies (equity-cash sizing
        # opts out via apply_premium_floor=False). This exceeds the
        # audit's 25-50%-of-premium floor suggestion on the safe side.
        risk_per_lot = max(stop_risk_per_lot, premium_at_risk_per_lot)
    if risk_per_lot <= Decimal("0"):
        return PositionSizingResult(
            lots=0,
            quantity=0,
            max_permitted_loss_inr=max_loss_budget,
            risk_per_lot_inr=risk_per_lot,
            total_max_loss_inr=Decimal("0.00"),
            capped_by_freeze=False,
            reason="NON_POSITIVE_LOT_RISK",
        )

    lots = int(max_loss_budget // risk_per_lot)
    capped = False
    if freeze_quantity is not None and freeze_quantity > 0:
        max_freeze_lots = max(0, freeze_quantity // lot_size)
        if lots > max_freeze_lots:
            lots = max_freeze_lots
            capped = True

    if lots <= 0:
        return PositionSizingResult(
            lots=0,
            quantity=0,
            max_permitted_loss_inr=max_loss_budget,
            risk_per_lot_inr=risk_per_lot,
            total_max_loss_inr=Decimal("0.00"),
            capped_by_freeze=capped,
            reason=f"PER_LOT_RISK_{risk_per_lot}_EXCEEDS_BUDGET_{max_loss_budget}",
            stop_risk_per_lot_inr=stop_risk_per_lot,
            premium_at_risk_per_lot_inr=premium_at_risk_per_lot,
        )

    qty = lots * lot_size
    total_loss = (risk_per_lot * Decimal(lots)).quantize(Decimal("0.01"))
    return PositionSizingResult(
        lots=lots,
        quantity=qty,
        max_permitted_loss_inr=max_loss_budget,
        risk_per_lot_inr=risk_per_lot,
        total_max_loss_inr=total_loss,
        capped_by_freeze=capped,
        reason="OK",
        stop_risk_per_lot_inr=stop_risk_per_lot,
        premium_at_risk_per_lot_inr=premium_at_risk_per_lot,
    )


def calculate_multi_leg_size(
    *,
    capital_inr: Decimal,
    risk_pct: Decimal,
    max_loss_per_lot_inr: Decimal,
    lot_size: int,
    freeze_quantity: int | None = None,
) -> PositionSizingResult:
    """FLOOR sizing for multi-leg defined-risk spreads using complete payoff max loss per lot."""
    max_loss_budget = (capital_inr * risk_pct / Decimal("100")).quantize(Decimal("0.01"))
    if max_loss_per_lot_inr <= Decimal("0") or lot_size <= 0:
        return PositionSizingResult(
            lots=0,
            quantity=0,
            max_permitted_loss_inr=max_loss_budget,
            risk_per_lot_inr=max_loss_per_lot_inr,
            total_max_loss_inr=Decimal("0.00"),
            capped_by_freeze=False,
            reason="INVALID_MULTI_LEG_MAX_LOSS",
        )

    lots = int(max_loss_budget // max_loss_per_lot_inr)
    capped = False
    if freeze_quantity is not None and freeze_quantity > 0:
        max_freeze_lots = max(0, freeze_quantity // lot_size)
        if lots > max_freeze_lots:
            lots = max_freeze_lots
            capped = True

    if lots <= 0:
        return PositionSizingResult(
            lots=0,
            quantity=0,
            max_permitted_loss_inr=max_loss_budget,
            risk_per_lot_inr=max_loss_per_lot_inr,
            total_max_loss_inr=Decimal("0.00"),
            capped_by_freeze=capped,
            reason=f"PER_LOT_LOSS_{max_loss_per_lot_inr}_EXCEEDS_BUDGET_{max_loss_budget}",
        )

    return PositionSizingResult(
        lots=lots,
        quantity=lots * lot_size,
        max_permitted_loss_inr=max_loss_budget,
        risk_per_lot_inr=max_loss_per_lot_inr,
        total_max_loss_inr=(max_loss_per_lot_inr * Decimal(lots)).quantize(Decimal("0.01")),
        capped_by_freeze=capped,
        reason="OK",
    )


def calculate_kelly_and_vix_adjusted_lots(
    *,
    base_lots: int,
    win_rate_pct: float | None = None,
    reward_to_risk: float | None = None,
    sample_count: int = 0,
    vix_level: float | None = None,
    vix_change_pct: float | None = None,
    capital_inr: Decimal | None = None,
    per_lot_loss_inr: Decimal | None = None,
) -> dict[str, Any]:
    """Scale position size conservatively for VIX spikes and fractional Quarter-Kelly expectancy.

    Strictly returns <= base_lots so RiskProfile & DeterministicRiskEngine limits are never exceeded.
    """
    safe_base = max(1, int(base_lots))
    vix_mult = 1.0
    notes: list[str] = []
    if vix_change_pct is not None and vix_change_pct >= 5.0:
        vix_mult = 0.5
        notes.append(f"VIX_SPIKE_HALF_SIZE (+{vix_change_pct:.1f}%)")
    elif vix_level is not None and vix_level >= 19.0:
        vix_mult = 0.5
        notes.append(f"HIGH_VIX_HALF_SIZE ({vix_level:.1f})")
    elif vix_level is not None and vix_level >= 16.5:
        vix_mult = 0.75
        notes.append(f"ELEVATED_VIX_REDUCED ({vix_level:.1f})")

    quarter_kelly_pct: float | None = None
    kelly_capped_lots = safe_base
    if (
        sample_count >= 10
        and win_rate_pct is not None
        and reward_to_risk is not None
        and reward_to_risk > 0
    ):
        p = max(0.01, min(0.95, win_rate_pct / 100.0))
        q = 1.0 - p
        b = reward_to_risk
        full_kelly = (p * b - q) / b
        if full_kelly <= 0:
            kelly_capped_lots = 0
            quarter_kelly_pct = 0.0
            notes.append("NON_POSITIVE_KELLY_NO_TRADE")
        else:
            q_kelly = max(0.0025, min(0.10, full_kelly * 0.25))
            quarter_kelly_pct = round(q_kelly * 100.0, 2)
            if capital_inr is not None and per_lot_loss_inr is not None and per_lot_loss_inr > Decimal("0"):
                kelly_budget = float(capital_inr) * q_kelly
                k_lots = int(Decimal(str(kelly_budget)) // per_lot_loss_inr)
                kelly_capped_lots = min(safe_base, k_lots)
                if kelly_capped_lots < safe_base:
                    notes.append(f"QUARTER_KELLY_CAP_{quarter_kelly_pct:.2f}%")

    if kelly_capped_lots <= 0:
        adjusted = 0
    elif vix_mult <= 0.5:
        # L-08: a VIX spike blocks a 1-lot trade outright instead of
        # silently keeping it at full size.
        adjusted = min(safe_base, int(kelly_capped_lots * vix_mult))
        if adjusted == 0:
            notes.append("VIX_SPIKE_BLOCKS_MIN_SIZE")
    else:
        adjusted = max(1, min(safe_base, int(kelly_capped_lots * vix_mult)))
    return {
        "adjusted_lots": adjusted,
        "vix_multiplier": vix_mult,
        "quarter_kelly_pct": quarter_kelly_pct,
        "notes": notes,
        "reason": "; ".join(notes) if notes else "FULL_BASE_LOTS",
    }
