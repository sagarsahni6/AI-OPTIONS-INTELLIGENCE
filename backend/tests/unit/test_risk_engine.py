from __future__ import annotations

from decimal import Decimal

from app.risk.sizing import calculate_long_option_size, calculate_multi_leg_size


def test_long_option_floor_position_sizing() -> None:
    # Capital=50,000, risk=1% -> budget=500. Entry=100, SL=96 (stop=4), lot=50 -> 1 lot risk=200 -> FLOOR(500/200)=2 lots
    res = calculate_long_option_size(
        capital_inr=Decimal("50000.00"),
        risk_pct=Decimal("1.00"),
        entry_price=Decimal("100.00"),
        stop_loss_price=Decimal("96.00"),
        lot_size=50,
        freeze_quantity=1800,
    )
    assert res.lots == 2
    assert res.quantity == 100
    assert res.total_max_loss_inr == Decimal("400.00")

    # Never round up to 1 lot if 1-lot risk exceeds budget (e.g. 500 budget, stop=20 * lot=75 = 1500)
    oversized = calculate_long_option_size(
        capital_inr=Decimal("50000.00"),
        risk_pct=Decimal("0.50"),
        entry_price=Decimal("150.00"),
        stop_loss_price=Decimal("130.00"),
        lot_size=75,
        freeze_quantity=1800,
    )
    assert oversized.lots == 0
    assert oversized.quantity == 0
    assert "EXCEEDS_BUDGET" in oversized.reason


def test_freeze_quantity_cap_and_multi_leg_sizing() -> None:
    res = calculate_multi_leg_size(
        capital_inr=Decimal("5000000.00"),
        risk_pct=Decimal("1.00"),
        max_loss_per_lot_inr=Decimal("500.00"),
        lot_size=75,
        freeze_quantity=1800,
    )
    assert res.capped_by_freeze is True
    assert res.quantity == 1800
    assert res.lots == 24
