"""R-multiple exit ladder for Equity Delivery — ONE implementation shared by
the live/paper monitor and the walk-forward backtester (sim/live parity).

Rules (long delivery positions):
- Book 40% of initial qty at +1R, move stop to breakeven.
- Book 30% of initial qty at +2R.
- Trail the remainder with an ATR trailing stop below the highest price.
- Time stop: exit if no +0.5R progress within ``time_stop_sessions``.
- Max hold: exit at ``max_sessions``.
- Gap-through-stop fills at the bar open (never at the stop price when the
  market gaps through it) — stops do not protect against gaps.
- Pyramiding only on >= +1R progress with the stop already raised to at
  least breakeven; averaging down is rejected in code.
"""

from __future__ import annotations

from dataclasses import dataclass, field

T1_FRACTION = 0.40
T2_FRACTION = 0.30
TRAIL_ATR_MULT = 1.5
PROGRESS_THRESHOLD_R = 0.5


@dataclass(frozen=True)
class LadderBar:
    """One evaluation bar (daily bar in backtests; session pseudo-bar live)."""

    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class LadderAction:
    kind: str  # PARTIAL_EXIT | FULL_EXIT | STOP_MOVED
    qty: int = 0
    price: float = 0.0
    # T1_BOOKED | T2_BOOKED | STOP_LOSS | GAP_STOP | TRAILING_SL |
    # BREAKEVEN_STOP | TIME_STOP | MAX_HOLD | BREAKEVEN | ATR_TRAIL
    reason: str = ""
    new_stop: float | None = None


@dataclass
class LadderState:
    entry_price: float
    initial_stop: float
    qty_initial: int
    atr: float
    stop: float = 0.0
    qty_open: int = 0
    t1_booked: bool = False
    t2_booked: bool = False
    sessions_held: int = 0
    highest_price: float = 0.0
    lowest_price: float = 0.0
    closed: bool = False
    time_stop_sessions: int = 10
    max_sessions: int = 15
    fills: list[tuple[int, float, str]] = field(default_factory=list)  # (qty, price, reason)

    def __post_init__(self) -> None:
        if self.stop <= 0:
            self.stop = self.initial_stop
        if self.qty_open <= 0:
            self.qty_open = self.qty_initial
        if self.highest_price <= 0:
            self.highest_price = self.entry_price
        if self.lowest_price <= 0:
            self.lowest_price = self.entry_price

    @property
    def r_unit(self) -> float:
        return max(0.01, self.entry_price - self.initial_stop)

    @property
    def t1_price(self) -> float:
        return self.entry_price + self.r_unit

    @property
    def t2_price(self) -> float:
        return self.entry_price + 2.0 * self.r_unit

    def unrealized_r(self, price: float) -> float:
        return (price - self.entry_price) / self.r_unit

    def mfe_r(self) -> float:
        return (self.highest_price - self.entry_price) / self.r_unit

    def mae_r(self) -> float:
        return (self.lowest_price - self.entry_price) / self.r_unit

    def gross_r_multiple(self) -> float:
        """Realized R from fills so far (gross of charges)."""
        if self.qty_initial <= 0:
            return 0.0
        return sum(
            ((px - self.entry_price) / self.r_unit) * (qty / self.qty_initial)
            for qty, px, _ in self.fills
        )


def _partial_qty(qty_initial: int, qty_open: int, fraction: float) -> int:
    """Shares to book for a ladder rung; 0 when a partial is impossible."""
    if qty_open <= 1:
        return 0
    qty = int(qty_initial * fraction)
    qty = max(1, qty)
    return min(qty, qty_open - 1)  # always leave a remainder for the trail


def _stop_reason(state: LadderState) -> str:
    if state.stop > state.entry_price:
        return "TRAILING_SL"
    if state.t1_booked and state.stop >= state.entry_price:
        return "BREAKEVEN_STOP"
    return "STOP_LOSS"


def advance_ladder(state: LadderState, bar: LadderBar, *, count_session: bool = True) -> list[LadderAction]:
    """Advance the ladder by one bar; mutates ``state`` and returns actions.

    Conservative intra-bar ordering: stop first, then T1, then T2, then
    trailing/time rules evaluated on the close.
    """
    actions: list[LadderAction] = []
    if state.closed or state.qty_open <= 0:
        return actions
    if count_session:
        state.sessions_held += 1
    state.highest_price = max(state.highest_price, bar.high)
    state.lowest_price = min(state.lowest_price, bar.low)

    # 1) Stop / gap-through-stop.
    if bar.low <= state.stop:
        gap = bar.open < state.stop
        fill = bar.open if gap else state.stop
        reason = "GAP_STOP" if gap else _stop_reason(state)
        qty = state.qty_open
        state.fills.append((qty, fill, reason))
        state.qty_open = 0
        state.closed = True
        actions.append(LadderAction(kind="FULL_EXIT", qty=qty, price=fill, reason=reason))
        return actions

    # 2) T1: book 40%, stop -> breakeven.
    if not state.t1_booked and bar.high >= state.t1_price:
        fill = bar.open if bar.open > state.t1_price else state.t1_price
        state.t1_booked = True
        qty = _partial_qty(state.qty_initial, state.qty_open, T1_FRACTION)
        if qty > 0:
            state.fills.append((qty, fill, "T1_BOOKED"))
            state.qty_open -= qty
            actions.append(LadderAction(kind="PARTIAL_EXIT", qty=qty, price=fill, reason="T1_BOOKED"))
        if state.stop < state.entry_price:
            state.stop = state.entry_price
            actions.append(
                LadderAction(kind="STOP_MOVED", reason="BREAKEVEN", new_stop=state.stop)
            )

    # 3) T2: book 30% of initial.
    if state.t1_booked and not state.t2_booked and bar.high >= state.t2_price:
        fill = bar.open if bar.open > state.t2_price else state.t2_price
        state.t2_booked = True
        qty = _partial_qty(state.qty_initial, state.qty_open, T2_FRACTION)
        if qty > 0:
            state.fills.append((qty, fill, "T2_BOOKED"))
            state.qty_open -= qty
            actions.append(LadderAction(kind="PARTIAL_EXIT", qty=qty, price=fill, reason="T2_BOOKED"))

    # 4) ATR trail on the remainder (active after T2).
    if state.t2_booked and state.qty_open > 0:
        trail = state.highest_price - TRAIL_ATR_MULT * max(state.atr, state.entry_price * 0.008)
        if trail > state.stop:
            state.stop = round(trail, 2)
            actions.append(LadderAction(kind="STOP_MOVED", reason="ATR_TRAIL", new_stop=state.stop))

    # 5) Time stop: no meaningful progress.
    if (
        state.qty_open > 0
        and state.sessions_held >= state.time_stop_sessions
        and state.mfe_r() < PROGRESS_THRESHOLD_R
    ):
        qty = state.qty_open
        state.fills.append((qty, bar.close, "TIME_STOP"))
        state.qty_open = 0
        state.closed = True
        actions.append(LadderAction(kind="FULL_EXIT", qty=qty, price=bar.close, reason="TIME_STOP"))
        return actions

    # 6) Max hold.
    if state.qty_open > 0 and state.sessions_held >= state.max_sessions:
        qty = state.qty_open
        state.fills.append((qty, bar.close, "MAX_HOLD"))
        state.qty_open = 0
        state.closed = True
        actions.append(LadderAction(kind="FULL_EXIT", qty=qty, price=bar.close, reason="MAX_HOLD"))
        return actions

    return actions


def validate_add_on(state: LadderState, *, add_price: float, add_qty: int) -> tuple[bool, list[str]]:
    """Pyramid gate: add-ons only on >= +1R progress with a raised stop.

    Averaging down (add price below entry) is always rejected.
    """
    reasons: list[str] = []
    if state.closed or state.qty_open <= 0:
        reasons.append("POSITION_CLOSED")
    if add_qty < 1:
        reasons.append("ADD_QTY_INVALID")
    if add_price < state.entry_price:
        reasons.append("AVERAGING_DOWN_FORBIDDEN")
    if state.unrealized_r(add_price) < 1.0:
        reasons.append("PYRAMID_REQUIRES_PLUS_1R")
    if state.stop < state.entry_price:
        reasons.append("PYRAMID_REQUIRES_RAISED_STOP")
    if add_qty > max(1, state.qty_initial // 2):
        reasons.append("PYRAMID_QTY_EXCEEDS_50PCT_INITIAL")
    return (not reasons), reasons


def net_r_multiple(
    *,
    entry_price: float,
    r_unit: float,
    qty_initial: int,
    fills: list[tuple[int, float, str]],
    total_charges_inr: float,
) -> float:
    """Net R multiple of a closed trade after all charges."""
    if qty_initial <= 0 or r_unit <= 0:
        return 0.0
    gross_inr = sum((px - entry_price) * qty for qty, px, _ in fills)
    risk_inr = r_unit * qty_initial
    return round((gross_inr - total_charges_inr) / risk_inr, 4)
