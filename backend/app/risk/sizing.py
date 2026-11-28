from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal


@dataclass(slots=True)
class PositionSizingResult:
    lots: int
    quantity: int
    max_permitted_loss_inr: Decimal
    risk_per_lot_inr: Decimal
    total_max_loss_inr: Decimal
    capped_by_freeze: bool
    reason: str


def calculate_long_option_size(
    *,
    capital_inr: Decimal,
    risk_pct: Decimal,
    entry_price: Decimal,
    stop_loss_price: Decimal,
    lot_size: int,
    freeze_quantity: int | None = None,
    estimated_charges_per_lot: Decimal = Decimal("0.00"),
) -> PositionSizingResult:
    """Section 10.2 exact FLOOR sizing for long options:
    Quantity = FLOOR(Maximum permitted trade loss / (Premium stop distance * Lot size)) * Lot size.
    """
    max_loss_budget = (capital_inr * risk_pct / Decimal("100")).quantize(Decimal("0.01"))
    stop_distance = entry_price - stop_loss_price

    if stop_distance <= Decimal("0") or lot_size <= 0:
        return PositionSizingResult(
            lots=0,
            quantity=0,
            max_permitted_loss_inr=max_loss_budget,
            risk_per_lot_inr=Decimal("0.00"),
            total_max_loss_inr=Decimal("0.00"),
            capped_by_freeze=False,
            reason="INVALID_STOP_DISTANCE_OR_LOT_SIZE",
        )

    risk_per_lot = (stop_distance * Decimal(lot_size) + estimated_charges_per_lot).quantize(Decimal("0.01"))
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

    lots = math.floor(float(max_loss_budget) / float(risk_per_lot))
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

    lots = math.floor(float(max_loss_budget) / float(max_loss_per_lot_inr))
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
