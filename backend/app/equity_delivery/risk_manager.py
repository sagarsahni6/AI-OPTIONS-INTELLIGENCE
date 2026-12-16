"""ATR-based Position Sizing, Hard Stop-Loss, Staged Targets (T1/T2), and Trailing SL."""

from __future__ import annotations

from dataclasses import dataclass

from app.equity_delivery.ensemble import DeliveryHorizon


def _round_tick(price: float, tick: float = 0.05) -> float:
    return round(round(price / tick) * tick, 2)


@dataclass(frozen=True)
class DeliveryRiskPlan:
    entry_price: float
    stop_loss: float
    target_1: float
    target_2: float
    suggested_qty: int
    atr_14: float
    risk_per_share: float
    max_risk_amount: float
    reward_risk_t1: float
    reward_risk_t2: float


class DeliveryRiskManager:
    """Computes ATR-based position sizing and manages trailing stops for Equity Delivery."""

    def __init__(
        self,
        total_delivery_capital: float = 500_000.0,
        max_risk_per_trade_pct: float = 0.015,  # 1.5% of capital per trade
        max_position_pct: float = 0.15,  # Cap single stock at 15% of capital
    ) -> None:
        self.total_delivery_capital = total_delivery_capital
        self.max_risk_per_trade_pct = max_risk_per_trade_pct
        self.max_position_pct = max_position_pct

    def build_risk_plan(
        self,
        entry_price: float,
        atr14: float,
        horizon: DeliveryHorizon,
    ) -> DeliveryRiskPlan:
        """Build ATR-sized position plan with hard SL and staged T1/T2 targets."""
        if entry_price <= 0:
            raise ValueError("entry_price must be positive")
        effective_atr = max(float(atr14), entry_price * 0.008)

        # Swing uses tighter ATR stop; Positional gives wider room; Breakout Radar uses tight stop & smaller sizing
        if horizon == DeliveryHorizon.BREAKOUT_RADAR:
            sl_mult = 1.5
            t1_rr = 2.0
            t2_rr = 4.0
            risk_pct = min(self.max_risk_per_trade_pct, 0.005)  # 0.5% risk cap for high-beta small-caps
            pos_cap_pct = min(self.max_position_pct, 0.08)  # Max 8% capital per breakout stock
        elif horizon == DeliveryHorizon.POSITIONAL:
            sl_mult = 2.5
            t1_rr = 2.0
            t2_rr = 4.0
            risk_pct = self.max_risk_per_trade_pct
            pos_cap_pct = self.max_position_pct
        else:
            sl_mult = 1.8
            t1_rr = 1.5
            t2_rr = 3.0
            risk_pct = self.max_risk_per_trade_pct
            pos_cap_pct = self.max_position_pct

        raw_risk = effective_atr * sl_mult
        stop_loss = _round_tick(max(0.05, entry_price - raw_risk))
        entry_rounded = _round_tick(entry_price)
        actual_risk = round(max(0.05, entry_rounded - stop_loss), 2)

        target_1 = _round_tick(entry_rounded + actual_risk * t1_rr)
        target_2 = _round_tick(entry_rounded + actual_risk * t2_rr)

        max_risk_amount = self.total_delivery_capital * risk_pct
        qty_by_risk = int(max_risk_amount // actual_risk) if actual_risk > 0 else 0
        max_qty_by_cap = int((self.total_delivery_capital * pos_cap_pct) // entry_rounded)
        suggested_qty = max(1, min(qty_by_risk, max_qty_by_cap))

        return DeliveryRiskPlan(
            entry_price=entry_rounded,
            stop_loss=stop_loss,
            target_1=target_1,
            target_2=target_2,
            suggested_qty=suggested_qty,
            atr_14=round(effective_atr, 2),
            risk_per_share=actual_risk,
            max_risk_amount=round(suggested_qty * actual_risk, 2),
            reward_risk_t1=t1_rr,
            reward_risk_t2=t2_rr,
        )

    @staticmethod
    def update_trailing_stop(
        entry_price: float,
        current_price: float,
        current_trailing_sl: float,
        target_1: float,
        atr14: float,
        horizon: DeliveryHorizon,
    ) -> tuple[float, bool]:
        """Ratchet trailing SL upward as price advances; move to breakeven once T1 is hit."""
        t1_hit = current_price >= target_1
        if horizon == DeliveryHorizon.BREAKOUT_RADAR:
            trail_mult = 1.2
        elif horizon == DeliveryHorizon.POSITIONAL:
            trail_mult = 2.0
        else:
            trail_mult = 1.5
        effective_atr = max(float(atr14), current_price * 0.008)
        atr_trail = _round_tick(current_price - effective_atr * trail_mult)

        new_sl = max(float(current_trailing_sl), atr_trail)
        if t1_hit:
            new_sl = max(new_sl, _round_tick(entry_price))  # Lock at least breakeven after T1

        return round(new_sl, 2), t1_hit
