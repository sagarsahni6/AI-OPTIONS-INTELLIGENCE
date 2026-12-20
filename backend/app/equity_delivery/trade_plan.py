"""Trigger-based trade plans for Equity Delivery (Layer 3).

Scanner output becomes a trade plan, not a buy button: entry trigger,
entry zone, no-chase cap, stop, T1 (+1R) / T2 (+2R), gap-aware size.
Plans expire after 3 sessions unfired. Every failed gate is recorded as a
veto reason — a non-actionable plan is still shown, with its reasons.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

SETUP_BREAKOUT = "BREAKOUT"
SETUP_PULLBACK = "PULLBACK"

PLAN_WAITING = "WAITING"
PLAN_TRIGGERED = "TRIGGERED"
PLAN_ENTERED = "ENTERED"
PLAN_EXPIRED = "EXPIRED"
PLAN_INVALIDATED = "INVALIDATED"

PLAN_VALID_SESSIONS = 3
ENTRY_ZONE_PCT = 0.01  # entry zone extends 1% above trigger
NO_CHASE_PCT = 0.02  # skip if price runs 2% past trigger
GAP_ATR_MULT = 1.5
STOP_ATR_MULT = 1.8


@dataclass(frozen=True)
class TradePlanDraft:
    symbol: str
    sector: str
    horizon: str
    setup_type: str
    universe_tier: str
    trigger_price: float
    entry_zone_low: float
    entry_zone_high: float
    no_chase_price: float
    stop_loss: float
    target_1: float
    target_2: float
    suggested_qty: int
    risk_inr: float
    r_unit: float
    reward_risk_t1: float
    reward_risk_t2: float
    atr_14: float
    rs_rank_pct: float | None
    regime_state: str
    accumulation_flag: bool
    actionable: bool
    veto_reasons: tuple[str, ...]
    valid_until: date
    reference_price: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "sector": self.sector,
            "horizon": self.horizon,
            "setup_type": self.setup_type,
            "universe_tier": self.universe_tier,
            "trigger_price": self.trigger_price,
            "entry_zone_low": self.entry_zone_low,
            "entry_zone_high": self.entry_zone_high,
            "no_chase_price": self.no_chase_price,
            "stop_loss": self.stop_loss,
            "target_1": self.target_1,
            "target_2": self.target_2,
            "suggested_qty": self.suggested_qty,
            "risk_inr": self.risk_inr,
            "reward_risk_t1": self.reward_risk_t1,
            "reward_risk_t2": self.reward_risk_t2,
            "atr_14": self.atr_14,
            "rs_rank_pct": self.rs_rank_pct,
            "regime_state": self.regime_state,
            "accumulation_flag": self.accumulation_flag,
            "actionable": self.actionable,
            "veto_reasons": list(self.veto_reasons),
            "valid_until": self.valid_until.isoformat(),
            "reference_price": self.reference_price,
        }


def _round_tick(price: float, tick: float = 0.05) -> float:
    return round(round(price / tick) * tick, 2)


def add_trading_sessions(start: date, sessions: int) -> date:
    """Advance by trading sessions (weekday approximation; exchange holidays
    are not modelled — the monitor enforces expiry by session count)."""
    out = start
    remaining = sessions
    while remaining > 0:
        out += timedelta(days=1)
        if out.weekday() < 5:
            remaining -= 1
    return out


def gap_aware_qty(
    *,
    capital_inr: float,
    risk_pct: float,
    size_multiplier: float,
    entry_price: float,
    stop_loss: float,
    atr14: float,
    max_position_pct: float = 0.15,
    available_cash_inr: float | None = None,
) -> tuple[int, float]:
    """qty = risk_budget / max(stop distance, 1.5*ATR), capped by position
    and cash limits. Returns (qty, risk_inr_at_stop)."""
    risk_budget = capital_inr * risk_pct * max(0.0, size_multiplier)
    stop_distance = max(0.05, entry_price - stop_loss)
    denom = max(stop_distance, GAP_ATR_MULT * max(atr14, entry_price * 0.008))
    qty_by_risk = int(risk_budget // denom) if denom > 0 else 0
    qty_by_cap = int((capital_inr * max_position_pct) // entry_price) if entry_price > 0 else 0
    qty = min(qty_by_risk, qty_by_cap)
    if available_cash_inr is not None and entry_price > 0:
        qty = min(qty, int(available_cash_inr // entry_price))
    qty = max(0, qty)
    return qty, round(qty * stop_distance, 2)


def build_trade_plan(
    *,
    symbol: str,
    sector: str,
    horizon: str,
    price: float,
    closes: list[float],
    highs: list[float],
    lows: list[float],
    ema20: float,
    ema50: float,
    atr14: float,
    universe_tier: str,
    universe_vetoes: tuple[str, ...],
    regime_state: str,
    regime_allows_longs: bool,
    regime_size_multiplier: float,
    rs_rank_pct: float | None,
    accumulation_flag: bool,
    event_blackout_reason: str,
    ai_score: float,
    min_actionable_score: float,
    capital_inr: float,
    risk_pct: float,
    portfolio_size_multiplier: float,
    available_cash_inr: float | None,
    today: date,
) -> TradePlanDraft:
    """Build a plan (actionable or vetoed-with-reasons) from scan context."""
    vetoes: list[str] = list(universe_vetoes)

    # Setup selection: breakout near 20d highs; pullback reclaim otherwise.
    hi20 = max(highs[-21:-1]) if len(highs) >= 21 else max(highs)
    lo10 = min(lows[-10:]) if len(lows) >= 10 else min(lows)
    range_pos = 0.5
    if len(highs) >= 20 and len(lows) >= 20:
        hi_r, lo_r = max(highs[-20:]), min(lows[-20:])
        range_pos = ((price - lo_r) / (hi_r - lo_r)) if hi_r > lo_r else 0.5

    dipped_below_ema20 = any(c < ema20 for c in closes[-4:-1]) if len(closes) >= 4 else False
    if range_pos >= 0.75 or price >= hi20 * 0.99:
        setup = SETUP_BREAKOUT
        trigger = _round_tick(max(hi20, price) + 0.05)
    elif price > ema50 and dipped_below_ema20:
        setup = SETUP_PULLBACK
        trigger = _round_tick(ema20 * 1.002)
    else:
        setup = SETUP_BREAKOUT
        trigger = _round_tick(hi20 + 0.05)

    entry_ref = trigger
    atr = max(float(atr14), entry_ref * 0.008)
    atr_stop = entry_ref - STOP_ATR_MULT * atr
    stop = _round_tick(min(atr_stop, lo10 - 0.05) if lo10 < entry_ref else atr_stop)
    if stop >= entry_ref - 0.5 * atr:
        vetoes.append("STOP_TOO_TIGHT: no structural room below trigger")
        stop = _round_tick(entry_ref - STOP_ATR_MULT * atr)
    r_unit = round(max(0.05, entry_ref - stop), 2)
    target_1 = _round_tick(entry_ref + r_unit)
    target_2 = _round_tick(entry_ref + 2.0 * r_unit)
    entry_zone_high = _round_tick(trigger * (1.0 + ENTRY_ZONE_PCT))
    no_chase = _round_tick(trigger * (1.0 + NO_CHASE_PCT))

    if price > no_chase:
        vetoes.append(f"CHASED: price ₹{price:.2f} already beyond no-chase ₹{no_chase:.2f}")

    # Gates.
    if not regime_allows_longs:
        vetoes.append(f"REGIME_GATE: {regime_state} blocks new delivery longs")
    if rs_rank_pct is None:
        vetoes.append("RS_UNAVAILABLE: relative strength could not be ranked")
    elif rs_rank_pct < 80.0:
        vetoes.append(f"RS_GATE: rank {rs_rank_pct:.0f}th pct below top-quintile (80)")
    if event_blackout_reason:
        vetoes.append(event_blackout_reason)
    if ai_score < min_actionable_score:
        vetoes.append(f"SCORE_GATE: AI score {ai_score:.1f} below actionable threshold {min_actionable_score:.0f}")
    if price <= ema50 and setup == SETUP_PULLBACK:
        vetoes.append("TREND_GATE: pullback setup requires price above EMA50")

    size_mult = regime_size_multiplier * portfolio_size_multiplier
    qty, risk_inr = gap_aware_qty(
        capital_inr=capital_inr,
        risk_pct=risk_pct,
        size_multiplier=size_mult,
        entry_price=entry_ref,
        stop_loss=stop,
        atr14=atr,
        available_cash_inr=available_cash_inr,
    )
    if qty < 1:
        vetoes.append("SIZE_ZERO: gap-aware sizing yields 0 shares at current capital/risk")

    actionable = not vetoes
    return TradePlanDraft(
        symbol=symbol,
        sector=sector,
        horizon=horizon,
        setup_type=setup,
        universe_tier=universe_tier,
        trigger_price=trigger,
        entry_zone_low=trigger,
        entry_zone_high=entry_zone_high,
        no_chase_price=no_chase,
        stop_loss=stop,
        target_1=target_1,
        target_2=target_2,
        suggested_qty=qty,
        risk_inr=risk_inr,
        r_unit=r_unit,
        reward_risk_t1=1.0,
        reward_risk_t2=2.0,
        atr_14=round(atr, 2),
        rs_rank_pct=rs_rank_pct,
        regime_state=regime_state,
        accumulation_flag=accumulation_flag,
        actionable=actionable,
        veto_reasons=tuple(vetoes),
        valid_until=add_trading_sessions(today, PLAN_VALID_SESSIONS),
        reference_price=round(price, 2),
    )


def evaluate_plan_trigger(
    *,
    status: str,
    sessions_waiting: int,
    trigger_price: float,
    no_chase_price: float,
    stop_loss: float,
    bar_high: float,
    bar_low: float,
    bar_close: float,
) -> tuple[str, str]:
    """Advance a WAITING plan against one session bar.

    Returns (new_status, reason). Invalidation (close below stop structure)
    takes precedence over trigger on the same bar (conservative).
    """
    if status != PLAN_WAITING:
        return status, ""
    if bar_close < stop_loss:
        return PLAN_INVALIDATED, "Structure broken: close below plan stop before entry"
    if sessions_waiting > PLAN_VALID_SESSIONS:
        return PLAN_EXPIRED, f"Trigger did not fire within {PLAN_VALID_SESSIONS} sessions"
    if bar_high >= trigger_price:
        if bar_close > no_chase_price:
            return PLAN_INVALIDATED, "Price ran beyond no-chase cap before entry"
        return PLAN_TRIGGERED, "Trigger fired"
    return PLAN_WAITING, ""
