"""AI Trade Review Coach (Tool 2).

Deterministic plan-adherence review for closed journal trades, with an
optional NVIDIA NIM narrative that is only shown when every number it cites
is grounded in the deterministic facts. The deterministic layer is the
source of truth: rules, tags and the next action are computed server-side
from recorded plan vs actual data, and anything the platform did not record
(MAE, basket MFE, a missing proposal, ...) is reported as unavailable
rather than estimated.

Nothing here trades: the coach only reads journal/position/proposal rows
and persists a review row.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import ModelProfile
from app.ai.grounding import assess_text_grounding, collect_numeric_values
from app.ai.models.router import resolve_model_profile_full
from app.ai.nim.client import NIMUnavailableError, NvidiaNIMClient
from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.models.advanced_tools import TradeReview
from app.models.paper import PaperAccount, PaperExecution, PaperOrder, PaperPosition
from app.models.strategy import StrategyVersion
from app.models.trading import BrokerOrder, Execution, Position, TradeJournal, TradeProposal
from app.risk.profit_gates import group_logical_journal_trades
from app.strategies.registry import STRATEGY_BY_CODE

logger = get_logger(__name__)

PROMPT_VERSION = "coach-v1"

# Rule thresholds (plan-adherence tolerances).
ENTRY_DEVIATION_TOLERANCE_PCT = Decimal("0.5")
SIZE_TOLERANCE_MULTIPLE = Decimal("1.05")
STOP_LOSS_TOLERANCE_MULTIPLE = Decimal("1.15")
STOP_FAIL_MULTIPLE = Decimal("1.30")
EARLY_EXIT_MFE_FRACTION = Decimal("0.8")
EARLY_EXIT_CAPTURE_FRACTION = Decimal("0.5")
TIME_STOP_TOLERANCE_MULTIPLE = Decimal("1.1")
COST_DRAG_MAX_FRACTION = Decimal("0.25")

RULE_TO_TAG: dict[str, str] = {
    "ENTRY_WITHIN_PLAN": "CHASED_ENTRY",
    "SIZE_WITHIN_PLAN": "OVERSIZED",
    "STOP_RESPECTED": "STOP_NOT_RESPECTED",
    "TARGET_DISCIPLINE": "EARLY_EXIT",
    "TIME_STOP_RESPECTED": "HELD_PAST_TIME_STOP",
    "REGIME_ALIGNMENT": "TRADED_AGAINST_REGIME",
    "COST_DRAG": "COST_DRAG_HIGH",
}

# Most costly process failure first; drives the single next action.
TAG_SEVERITY_ORDER: tuple[str, ...] = (
    "STOP_NOT_RESPECTED",
    "OVERSIZED",
    "CHASED_ENTRY",
    "TRADED_AGAINST_REGIME",
    "HELD_PAST_TIME_STOP",
    "EARLY_EXIT",
    "COST_DRAG_HIGH",
)

CLOSED_OUTCOMES = ("WIN", "LOSS", "BREAKEVEN")

# Regime labels that mean "no usable regime was recorded" — never judged.
UNJUDGEABLE_REGIMES = {"", "UNKNOWN", "INSUFFICIENT_DATA", "LIVE_SESSION"}

_FUZZY_WINDOW = timedelta(minutes=10)

_COACH_SYSTEM_PROMPT = (
    "You are a trade-review coach for an options trader. You receive deterministic "
    "facts about ONE closed trade: what was planned, what actually happened, and "
    "server-computed plan-adherence rule checks with mistake tags. Respond ONLY "
    'with a JSON object {"summary": string, "observations": [string], '
    '"next_action": string}. Rules: cite ONLY numbers that appear in the payload; '
    "never invent prices, percentages, amounts or counts. If a value is null or "
    "listed under data_gaps, say it is unavailable instead of estimating it. "
    "summary: 2-3 sentences on how well the trade followed its plan. observations: "
    "at most 4 short bullets, each tied to a rule check or fact. next_action: one "
    "concrete process action for the next trade. Refer to rule checks by name "
    "instead of counting them. Coach process adherence only; do "
    "not predict markets and do not recommend specific trades."
)


# --------------------------------------------------------------------- utils


def _d(value: Any) -> Decimal | None:
    """Coerce Decimal/float/int/str to Decimal; None when unavailable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _dec_str(value: Decimal | None, places: str | None = None) -> str | None:
    if value is None:
        return None
    if places is not None:
        value = value.quantize(Decimal(places))
    return str(value)


def _money(value: Decimal | None) -> str | None:
    return _dec_str(value, "0.01")


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _exit_flags(exit_reason: str | None) -> dict[str, bool]:
    """Classify a recorded exit reason (substring match on platform codes)."""
    text = (exit_reason or "").upper()
    return {
        "stop": any(marker in text for marker in ("STOP", "TRAIL")),
        "target": "TARGET" in text,
        "time": any(marker in text for marker in ("TIME", "FLATTEN", "SQUARE", "EXPIR")),
    }


def compute_entry_deviation_pct(
    entry_price: Decimal | None, planned_entry: Decimal | None, side: str | None
) -> Decimal | None:
    """Adverse-signed entry deviation in percent points.

    Positive means the fill was worse than plan: for BUY, paying above the
    planned price; for SELL, selling below it. Negative is a better-than-
    plan fill.
    """
    if entry_price is None or planned_entry is None or planned_entry == 0:
        return None
    side_norm = (side or "").upper()
    if side_norm == "BUY":
        deviation = (entry_price - planned_entry) / planned_entry
    elif side_norm == "SELL":
        deviation = (planned_entry - entry_price) / planned_entry
    else:
        return None
    return (deviation * Decimal("100")).quantize(Decimal("0.0001"))


def compute_r_multiple(net_pnl_inr: Decimal | None, planned_risk_inr: Decimal | None) -> Decimal | None:
    if net_pnl_inr is None or planned_risk_inr is None or planned_risk_inr <= 0:
        return None
    return (net_pnl_inr / planned_risk_inr).quantize(Decimal("0.0001"))


def _fmt_num(value: Decimal | None, places: int = 2) -> str:
    if value is None:
        return "unavailable"
    text = f"{value:,.{places}f}"
    return text


def _fmt_inr(value: Decimal | None) -> str:
    if value is None:
        return "unavailable"
    return f"₹{_fmt_num(value, 2)}"


# ----------------------------------------------------------- context assembly


async def _fetch_logical_trade(db: AsyncSession, journal: TradeJournal) -> dict[str, Any]:
    """Collapse sibling journal rows (basket legs) into one logical trade."""
    anchor = _aware(journal.entry_ts) or _aware(journal.created_at) or utc_now()
    window_start = anchor - timedelta(days=2)
    window_end = anchor + timedelta(days=2)
    stmt = (
        select(TradeJournal)
        .where(TradeJournal.user_id == journal.user_id)
        .where(TradeJournal.created_at >= window_start - timedelta(days=1))
        .where(TradeJournal.created_at <= window_end + timedelta(days=1))
        .order_by(TradeJournal.created_at.asc())
        .limit(500)
    )
    rows = list((await db.scalars(stmt)).all())
    if journal.id not in {r.id for r in rows}:
        rows.append(journal)
    for trade in group_logical_journal_trades(rows):
        if any(leg.id == journal.id for leg in trade["legs"]):
            return trade
    # Defensive fallback: the journal row alone.
    return group_logical_journal_trades([journal])[0]


async def _match_live_positions(db: AsyncSession, journal: TradeJournal) -> tuple[list[Position], str]:
    snap = journal.decision_snapshot or {}
    stamped_id = _parse_uuid(snap.get("position_id")) if snap.get("position_id") else None
    if stamped_id is not None:
        pos = await db.scalar(select(Position).where(Position.id == stamped_id, Position.user_id == journal.user_id))
        if pos is not None:
            if pos.basket_id is not None:
                legs = list(
                    (
                        await db.scalars(
                            select(Position).where(
                                Position.user_id == journal.user_id,
                                Position.basket_id == pos.basket_id,
                            )
                        )
                    ).all()
                )
                return legs or [pos], "EXACT_BASKET"
            return [pos], "EXACT_PROPOSAL"
    if journal.proposal_id is not None:
        legs = list(
            (
                await db.scalars(
                    select(Position).where(
                        Position.user_id == journal.user_id,
                        Position.proposal_id == journal.proposal_id,
                    )
                )
            ).all()
        )
        if legs:
            quality = "EXACT_BASKET" if len(legs) > 1 or legs[0].basket_id is not None else "EXACT_PROPOSAL"
            return legs, quality
    basket_raw = snap.get("basket_id")
    basket_id = _parse_uuid(basket_raw) if basket_raw else None
    if basket_id is not None:
        legs = list(
            (
                await db.scalars(
                    select(Position).where(Position.user_id == journal.user_id, Position.basket_id == basket_id)
                )
            ).all()
        )
        if legs:
            return legs, "EXACT_BASKET"
    return [], "NONE"


async def _match_paper_positions(db: AsyncSession, journal: TradeJournal) -> tuple[list[PaperPosition], str]:
    snap = journal.decision_snapshot or {}
    account = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == journal.user_id))
    if account is None:
        return [], "NONE"
    stamped_id = _parse_uuid(snap.get("paper_position_id")) if snap.get("paper_position_id") else None
    if stamped_id is not None:
        pos = await db.scalar(
            select(PaperPosition).where(PaperPosition.id == stamped_id, PaperPosition.paper_account_id == account.id)
        )
        if pos is not None:
            if pos.basket_id is not None:
                legs = list(
                    (
                        await db.scalars(
                            select(PaperPosition).where(
                                PaperPosition.paper_account_id == account.id,
                                PaperPosition.basket_id == pos.basket_id,
                            )
                        )
                    ).all()
                )
                return legs or [pos], "EXACT_BASKET"
            return [pos], "EXACT_BASKET"
    basket_raw = snap.get("basket_id")
    basket_id = _parse_uuid(basket_raw) if basket_raw else None
    if basket_id is not None:
        legs = list(
            (
                await db.scalars(
                    select(PaperPosition).where(
                        PaperPosition.paper_account_id == account.id,
                        PaperPosition.basket_id == basket_id,
                    )
                )
            ).all()
        )
        if legs:
            return legs, "EXACT_BASKET"
    # Fuzzy: same symbol, opened within ±10 min of journal entry (or closed
    # within ±10 min of journal exit when entry is missing).
    entry_ts = _aware(journal.entry_ts)
    exit_ts = _aware(journal.exit_ts)
    if entry_ts is None and exit_ts is None:
        return [], "NONE"
    candidates = list(
        (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == account.id,
                    PaperPosition.trading_symbol == journal.trading_symbol,
                )
            )
        ).all()
    )
    best: PaperPosition | None = None
    best_score: float | None = None
    for pos in candidates:
        opened = _aware(pos.opened_at)
        closed = _aware(pos.closed_at)
        opened_ok = entry_ts is not None and opened is not None and abs(opened - entry_ts) <= _FUZZY_WINDOW
        closed_ok = exit_ts is not None and closed is not None and abs(closed - exit_ts) <= _FUZZY_WINDOW
        if not (opened_ok or closed_ok):
            continue
        score = 0.0
        if entry_ts is not None and opened is not None:
            score += abs((opened - entry_ts).total_seconds())
        if exit_ts is not None and closed is not None:
            score += abs((closed - exit_ts).total_seconds())
        if best_score is None or score < best_score:
            best, best_score = pos, score
    if best is None:
        return [], "NONE"
    if best.basket_id is not None:
        legs = list(
            (
                await db.scalars(
                    select(PaperPosition).where(
                        PaperPosition.paper_account_id == account.id,
                        PaperPosition.basket_id == best.basket_id,
                    )
                )
            ).all()
        )
        return legs or [best], "FUZZY"
    return [best], "FUZZY"


async def _find_paper_orders(
    db: AsyncSession,
    journal: TradeJournal,
    positions: list[PaperPosition],
) -> list[PaperOrder]:
    account = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == journal.user_id))
    if account is None:
        return []
    basket_ids = {p.basket_id for p in positions if p.basket_id is not None}
    snap_basket = _parse_uuid((journal.decision_snapshot or {}).get("basket_id") or "")
    if snap_basket is not None:
        basket_ids.add(snap_basket)
    if basket_ids:
        orders = list(
            (
                await db.scalars(
                    select(PaperOrder).where(
                        PaperOrder.paper_account_id == account.id,
                        PaperOrder.basket_id.in_(basket_ids),
                    )
                )
            ).all()
        )
        if orders:
            return orders
    entry_ts = _aware(journal.entry_ts)
    if entry_ts is None:
        return []
    orders = list(
        (
            await db.scalars(
                select(PaperOrder).where(
                    PaperOrder.paper_account_id == account.id,
                    PaperOrder.trading_symbol == journal.trading_symbol,
                )
            )
        ).all()
    )
    return [
        o
        for o in orders
        if _aware(o.created_at) is not None and abs(_aware(o.created_at) - entry_ts) <= _FUZZY_WINDOW  # type: ignore[operator]
    ]


async def _load_proposal(
    db: AsyncSession, journal: TradeJournal, paper_orders: list[PaperOrder]
) -> TradeProposal | None:
    proposal_id = journal.proposal_id
    if proposal_id is None:
        for order in paper_orders:
            if order.proposal_id is not None:
                proposal_id = order.proposal_id
                break
    if proposal_id is None:
        return None
    proposal = await db.scalar(select(TradeProposal).where(TradeProposal.id == proposal_id))
    if proposal is None or proposal.user_id != journal.user_id:
        return None
    return proposal


async def _live_slippage_vs_mid(db: AsyncSession, proposal: TradeProposal | None) -> Decimal | None:
    if proposal is None:
        return None
    orders = list((await db.scalars(select(BrokerOrder).where(BrokerOrder.proposal_id == proposal.id))).all())
    if not orders:
        return None
    executions = list(
        (await db.scalars(select(Execution).where(Execution.broker_order_id_fk.in_([o.id for o in orders])))).all()
    )
    values = [e.slippage_vs_mid_inr for e in executions if e.slippage_vs_mid_inr is not None]
    if not values:
        return None
    return sum(values, Decimal("0.00")).quantize(Decimal("0.01"))


async def _paper_slippage_approx(db: AsyncSession, paper_orders: list[PaperOrder]) -> Decimal | None:
    if not paper_orders:
        return None
    executions = list(
        (
            await db.scalars(
                select(PaperExecution).where(PaperExecution.paper_order_id.in_([o.id for o in paper_orders]))
            )
        ).all()
    )
    if not executions:
        return None
    total = sum((e.slippage_points * Decimal(e.quantity) for e in executions), Decimal("0.00"))
    return total.quantize(Decimal("0.01"))


def _serialize_logical(logical: Mapping[str, Any]) -> dict[str, Any]:
    legs = logical.get("legs") or []
    return {
        "leg_count": len(legs),
        "strategy_code": logical.get("strategy_code"),
        "market_regime": logical.get("market_regime"),
        "underlying_name": logical.get("underlying_name"),
        "execution_mode": logical.get("execution_mode"),
        "outcome_status": logical.get("outcome_status"),
        "net_pnl_inr": _money(_d(logical.get("net_pnl_inr"))),
        "gross_pnl_inr": _money(_d(logical.get("gross_pnl_inr"))),
        "charges_inr": _money(_d(logical.get("charges_inr"))),
        "slippage_inr": _money(_d(logical.get("slippage_inr"))),
        "entry_ts": logical["entry_ts"].isoformat() if logical.get("entry_ts") else None,
        "exit_ts": logical["exit_ts"].isoformat() if logical.get("exit_ts") else None,
        "is_win": bool(logical.get("is_win")),
        "legs": [
            {
                "journal_id": str(leg.id),
                "trading_symbol": leg.trading_symbol,
                "net_pnl_inr": _money(leg.net_pnl_inr),
                "charges_inr": _money(leg.charges_inr),
                "outcome_status": leg.outcome_status,
            }
            for leg in legs
        ],
    }


def _serialize_facts(numeric: Mapping[str, Any]) -> dict[str, Any]:
    def money(key: str) -> str | None:
        return _money(_d(numeric.get(key)))

    def price(key: str) -> str | None:
        return _dec_str(_d(numeric.get(key)))

    def ratio(key: str) -> str | None:
        return _dec_str(_d(numeric.get(key)), "0.0001")

    return {
        "execution_mode": numeric.get("execution_mode"),
        "strategy_code": numeric.get("strategy_code"),
        "underlying_name": numeric.get("underlying_name"),
        "trading_symbol": numeric.get("trading_symbol"),
        "market_regime": numeric.get("market_regime"),
        "outcome_status": numeric.get("outcome_status"),
        "is_basket": bool(numeric.get("is_basket")),
        "leg_count": numeric.get("leg_count"),
        "side": numeric.get("side"),
        "entry_price": price("entry_price"),
        "exit_price": price("exit_price"),
        "quantity": numeric.get("quantity"),
        "planned_entry": price("planned_entry"),
        "planned_entry_source": numeric.get("planned_entry_source"),
        "planned_stop": price("planned_stop"),
        "planned_target": price("planned_target"),
        "planned_risk_inr": money("planned_risk_inr"),
        "planned_risk_source": numeric.get("planned_risk_source"),
        "planned_rr": ratio("planned_rr"),
        "actual_risk_inr": money("actual_risk_inr"),
        "max_holding_minutes": numeric.get("max_holding_minutes"),
        "hold_minutes": _dec_str(_d(numeric.get("hold_minutes")), "0.1"),
        "entry_deviation_pct": ratio("entry_deviation_pct"),
        "exit_reason": numeric.get("exit_reason"),
        "mfe_r": ratio("mfe_r"),
        "mfe_unavailable_reason": numeric.get("mfe_unavailable_reason"),
        "mae_r": None,
        "mae_unavailable_reason": numeric.get("mae_unavailable_reason"),
        "slippage_vs_mid_inr": money("slippage_vs_mid_inr"),
        "slippage_approx": bool(numeric.get("slippage_approx")),
        "charges_inr": money("charges_inr"),
        "slippage_inr": money("slippage_inr"),
        "cost_total_inr": money("cost_total_inr"),
        "net_pnl_inr": money("net_pnl_inr"),
        "gross_pnl_inr": money("gross_pnl_inr"),
        "r_multiple": ratio("r_multiple"),
        "eligible_regimes": numeric.get("eligible_regimes"),
        "match_quality": numeric.get("match_quality"),
        "entry_ts": numeric.get("entry_ts"),
        "exit_ts": numeric.get("exit_ts"),
        "legs": numeric.get("legs") or [],
    }


async def assemble_trade_context(db: AsyncSession, journal: TradeJournal) -> dict[str, Any]:
    """Assemble plan-vs-actual facts for one journal entry's logical trade.

    Returns serialized facts plus a parallel numeric facts dict (Decimals)
    used by the rule engine and NIM grounding. Every missing piece is named
    in ``data_gaps`` — nothing is estimated.
    """
    logical = await _fetch_logical_trade(db, journal)
    legs: list[TradeJournal] = logical["legs"]
    is_paper = (journal.execution_mode or "").upper() == "PAPER"
    data_gaps: list[str] = []

    paper_positions: list[PaperPosition] = []
    live_positions: list[Position] = []
    paper_orders: list[PaperOrder] = []
    if is_paper:
        paper_positions, match_quality = await _match_paper_positions(db, journal)
        paper_orders = await _find_paper_orders(db, journal, paper_positions)
    else:
        live_positions, match_quality = await _match_live_positions(db, journal)

    positions: list[Any] = paper_positions or live_positions
    proposal = await _load_proposal(db, journal, paper_orders)

    strategy_version: StrategyVersion | None = None
    if proposal is not None:
        strategy_version = await db.scalar(
            select(StrategyVersion).where(StrategyVersion.id == proposal.strategy_version_id)
        )
    catalog_spec = STRATEGY_BY_CODE.get((journal.strategy_code or "").upper())

    is_basket = len(legs) > 1 or len(positions) > 1
    single = positions[0] if len(positions) == 1 else None

    if match_quality == "NONE":
        data_gaps.append("No matching position found; entry/exit prices and stops are unavailable.")
    elif match_quality == "FUZZY":
        data_gaps.append(
            "Position matched fuzzily (same symbol, opened/closed within 10 minutes of the journal timestamps)."
        )
    if proposal is None:
        data_gaps.append("No linked trade proposal; planned entry and planned risk come from position records only.")

    # --- actuals -----------------------------------------------------------
    side: str | None = None
    entry_price: Decimal | None = None
    exit_price: Decimal | None = None
    quantity: int | None = None
    initial_stop: Decimal | None = None
    final_stop: Decimal | None = None
    position_target: Decimal | None = None
    highest_favorable: Decimal | None = None
    exit_reason: str | None = None
    basket_stop: Decimal | None = None
    legs_detail: list[dict[str, Any]] = []

    for pos in positions:
        legs_detail.append(
            {
                "trading_symbol": pos.trading_symbol,
                "side": pos.side,
                "quantity": pos.quantity,
                "entry_price": _dec_str(pos.average_entry_price),
                "exit_price": _dec_str(pos.current_price),
                "initial_stop": _dec_str(pos.initial_stop_loss_price),
                "target_price": _dec_str(pos.target_price),
                "realized_pnl_inr": _money(pos.realized_pnl_inr),
                "exit_reason": pos.exit_reason,
            }
        )
        if is_paper and basket_stop is None and pos.basket_stop_loss_inr is not None:
            basket_stop = pos.basket_stop_loss_inr

    if single is not None:
        side = (single.side or "").upper() or None
        entry_price = single.average_entry_price
        exit_price = single.current_price
        quantity = single.quantity
        initial_stop = single.initial_stop_loss_price
        final_stop = single.stop_loss_price
        position_target = single.target_price
        highest_favorable = single.highest_favorable_price
        exit_reason = single.exit_reason
        if (single.status or "").upper() != "CLOSED":
            data_gaps.append("Matched position is not marked CLOSED; exit price is its last recorded price.")
    elif is_basket:
        side = "MULTI"
        exit_reason = next((p.exit_reason for p in positions if p.exit_reason), None)
        data_gaps.append("Basket trade: entry/exit prices are per leg (see legs detail), not a single price.")
    if side is None:
        snap_side = (journal.decision_snapshot or {}).get("side")
        side = str(snap_side).upper() if snap_side else (proposal.side.upper() if proposal else None)
    if exit_reason is None:
        exit_reason = journal.notes
    if initial_stop is None and final_stop is not None and single is not None:
        initial_stop = final_stop
        data_gaps.append("Initial stop was not recorded; the final (possibly trailed) stop is used for risk math.")

    # --- plan --------------------------------------------------------------
    planned_entry: Decimal | None = None
    planned_entry_source: str | None = None
    planned_stop: Decimal | None = None
    planned_target: Decimal | None = None
    planned_rr: Decimal | None = None
    planned_risk: Decimal | None = None
    planned_risk_source: str | None = None
    if proposal is not None:
        planned_risk = proposal.max_loss_inr
        planned_risk_source = "proposal"
        planned_rr = proposal.reward_to_risk
        if not is_basket:
            planned_entry = proposal.proposed_entry_price
            planned_entry_source = "proposal"
            planned_stop = proposal.stop_loss_price
            planned_target = proposal.target_price
    if planned_entry is None and not is_basket:
        limit_order = next((o for o in paper_orders if o.limit_price is not None), None)
        if limit_order is not None:
            planned_entry = limit_order.limit_price
            planned_entry_source = "paper_order_limit"
    if planned_stop is None and not is_basket:
        planned_stop = initial_stop
    if planned_target is None and not is_basket:
        planned_target = position_target
    if (
        planned_rr is None
        and not is_basket
        and planned_entry is not None
        and planned_stop is not None
        and planned_target is not None
    ):
        risk_per_unit = abs(planned_entry - planned_stop)
        if risk_per_unit > 0:
            planned_rr = (abs(planned_target - planned_entry) / risk_per_unit).quantize(Decimal("0.0001"))
    if planned_risk is None and basket_stop is not None:
        planned_risk = basket_stop
        planned_risk_source = "basket_stop"
        data_gaps.append("Planned risk uses the recorded basket stop, which may have been trailed after entry.")
    if (
        planned_risk is None
        and single is not None
        and entry_price is not None
        and initial_stop is not None
        and quantity
    ):
        planned_risk = (abs(entry_price - initial_stop) * Decimal(quantity)).quantize(Decimal("0.01"))
        planned_risk_source = "derived_from_initial_stop"
        data_gaps.append("Planned risk derived from the trade's own initial stop (no independent proposal plan).")
    if planned_risk is None or planned_risk <= 0:
        planned_risk = None
        data_gaps.append("Planned risk unavailable; R-multiple and risk-based rules cannot be judged.")
    if planned_entry is None and not is_basket:
        data_gaps.append("Planned entry price unavailable; entry deviation cannot be judged.")

    actual_risk: Decimal | None = None
    if single is not None and entry_price is not None and initial_stop is not None and quantity:
        actual_risk = (abs(entry_price - initial_stop) * Decimal(quantity)).quantize(Decimal("0.01"))
    elif is_basket and basket_stop is not None:
        actual_risk = basket_stop

    # --- holding / regime --------------------------------------------------
    max_holding: int | None = None
    eligible_regimes: list[str] | None = None
    if strategy_version is not None:
        max_holding = strategy_version.max_holding_minutes
        regimes = [str(r).upper() for r in (strategy_version.eligible_regimes or []) if str(r).strip()]
        eligible_regimes = regimes or None
    if catalog_spec is not None:
        if max_holding is None:
            max_holding = catalog_spec.max_holding_minutes
        if eligible_regimes is None:
            eligible_regimes = [r.upper() for r in catalog_spec.eligible_regimes] or None
    if max_holding is None:
        data_gaps.append("Maximum holding time unavailable (no strategy version or catalog entry).")
    if eligible_regimes is None:
        data_gaps.append("Eligible regimes unavailable (strategy not in catalog and no strategy version).")

    entry_ts = _aware(logical.get("entry_ts"))
    exit_ts = _aware(logical.get("exit_ts"))
    hold_minutes: Decimal | None = None
    if entry_ts is not None and exit_ts is not None:
        hold_minutes = Decimal(str((exit_ts - entry_ts).total_seconds() / 60.0)).quantize(Decimal("0.1"))
    else:
        data_gaps.append("Entry/exit timestamps incomplete; holding time cannot be judged.")

    # --- excursion / costs -------------------------------------------------
    mfe_r: Decimal | None = None
    mfe_unavailable_reason: str | None = None
    if is_basket:
        mfe_unavailable_reason = "Basket MFE is not recorded per leg (the head leg stores peak basket MTM in rupees)."
        data_gaps.append(mfe_unavailable_reason)
    elif single is None:
        mfe_unavailable_reason = "No matched position; favourable excursion was not recorded."
    elif highest_favorable is None or entry_price is None or initial_stop is None:
        mfe_unavailable_reason = "Highest favourable price or initial stop not recorded."
        data_gaps.append(mfe_unavailable_reason)
    else:
        risk_per_unit = abs(entry_price - initial_stop)
        if risk_per_unit <= 0:
            mfe_unavailable_reason = "Initial stop equals entry price; risk per unit is zero."
            data_gaps.append(mfe_unavailable_reason)
        else:
            excursion = (
                highest_favorable - entry_price if (side or "").upper() == "BUY" else entry_price - highest_favorable
            )
            mfe_r = (excursion / risk_per_unit).quantize(Decimal("0.0001"))

    mae_unavailable_reason = "MAE (maximum adverse excursion) is not recorded by the platform."
    data_gaps.append(mae_unavailable_reason)

    slippage_vs_mid: Decimal | None = None
    slippage_approx = False
    if is_paper:
        slippage_vs_mid = await _paper_slippage_approx(db, paper_orders)
        slippage_approx = slippage_vs_mid is not None
        if slippage_vs_mid is None:
            data_gaps.append("Paper fill slippage unavailable (no paper executions linked).")
    else:
        slippage_vs_mid = await _live_slippage_vs_mid(db, proposal)
        if slippage_vs_mid is None:
            data_gaps.append("Slippage vs arrival mid unavailable (no execution slippage recorded).")

    net_pnl = _d(logical.get("net_pnl_inr")) or Decimal("0.00")
    gross_pnl = _d(logical.get("gross_pnl_inr"))
    charges = _d(logical.get("charges_inr")) or Decimal("0.00")
    journal_slippage = _d(logical.get("slippage_inr")) or Decimal("0.00")
    cost_slippage = slippage_vs_mid if slippage_vs_mid is not None else journal_slippage
    cost_total = (charges + abs(cost_slippage)).quantize(Decimal("0.01"))

    numeric_facts: dict[str, Any] = {
        "execution_mode": (journal.execution_mode or "").upper(),
        "strategy_code": (journal.strategy_code or "").upper(),
        "underlying_name": journal.underlying_name,
        "trading_symbol": journal.trading_symbol,
        "market_regime": (journal.market_regime or "").upper(),
        "outcome_status": (journal.outcome_status or "").upper(),
        "is_basket": is_basket,
        "leg_count": len(legs),
        "side": side,
        "entry_price": entry_price,
        "exit_price": exit_price,
        "quantity": quantity,
        "planned_entry": planned_entry,
        "planned_entry_source": planned_entry_source,
        "planned_stop": planned_stop,
        "planned_target": planned_target,
        "planned_risk_inr": planned_risk,
        "planned_risk_source": planned_risk_source,
        "planned_rr": planned_rr,
        "actual_risk_inr": actual_risk,
        "max_holding_minutes": max_holding,
        "hold_minutes": hold_minutes,
        "entry_deviation_pct": compute_entry_deviation_pct(entry_price, planned_entry, side),
        "exit_reason": exit_reason,
        "mfe_r": mfe_r,
        "mfe_unavailable_reason": mfe_unavailable_reason,
        "mae_r": None,
        "mae_unavailable_reason": mae_unavailable_reason,
        "slippage_vs_mid_inr": slippage_vs_mid,
        "slippage_approx": slippage_approx,
        "charges_inr": charges,
        "slippage_inr": journal_slippage,
        "cost_total_inr": cost_total,
        "net_pnl_inr": net_pnl,
        "gross_pnl_inr": gross_pnl,
        "r_multiple": compute_r_multiple(net_pnl, planned_risk),
        "eligible_regimes": eligible_regimes,
        "match_quality": match_quality,
        "entry_ts": entry_ts.isoformat() if entry_ts else None,
        "exit_ts": exit_ts.isoformat() if exit_ts else None,
        "legs": legs_detail,
    }

    return {
        "journal": {
            "id": str(journal.id),
            "execution_mode": journal.execution_mode,
            "underlying_name": journal.underlying_name,
            "trading_symbol": journal.trading_symbol,
            "strategy_code": journal.strategy_code,
            "market_regime": journal.market_regime,
            "outcome_status": journal.outcome_status,
            "net_pnl_inr": _money(journal.net_pnl_inr),
            "charges_inr": _money(journal.charges_inr),
            "slippage_inr": _money(journal.slippage_inr),
            "entry_ts": journal.entry_ts.isoformat() if journal.entry_ts else None,
            "exit_ts": journal.exit_ts.isoformat() if journal.exit_ts else None,
            "notes": journal.notes,
            "proposal_id": str(journal.proposal_id) if journal.proposal_id else None,
        },
        "logical_trade": _serialize_logical(logical),
        "facts": _serialize_facts(numeric_facts),
        "numeric_facts": numeric_facts,
        "match_quality": match_quality,
        "data_gaps": data_gaps,
    }


# ---------------------------------------------------------------------- rules


def _rule(rule: str, status: str, detail: str, evidence: Mapping[str, Any]) -> dict[str, Any]:
    return {"rule": rule, "status": status, "detail": detail, "evidence": dict(evidence)}


def evaluate_rules(facts: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Pure plan-adherence checks over numeric facts (Decimals or coercible)."""
    results: list[dict[str, Any]] = []
    planned_risk = _d(facts.get("planned_risk_inr"))
    net_pnl = _d(facts.get("net_pnl_inr"))
    flags = _exit_flags(str(facts.get("exit_reason") or "") or None)

    # ENTRY_WITHIN_PLAN
    deviation = _d(facts.get("entry_deviation_pct"))
    if deviation is None:
        deviation = compute_entry_deviation_pct(
            _d(facts.get("entry_price")), _d(facts.get("planned_entry")), str(facts.get("side") or "") or None
        )
    if deviation is None:
        results.append(
            _rule(
                "ENTRY_WITHIN_PLAN",
                "UNKNOWN",
                "Planned entry or actual fill unavailable; entry discipline cannot be judged.",
                {
                    "planned_entry": _dec_str(_d(facts.get("planned_entry"))),
                    "entry_price": _dec_str(_d(facts.get("entry_price"))),
                },
            )
        )
    elif deviation > ENTRY_DEVIATION_TOLERANCE_PCT:
        results.append(
            _rule(
                "ENTRY_WITHIN_PLAN",
                "FAIL",
                f"Fill was {_fmt_num(deviation)}% worse than the planned entry "
                f"(tolerance {ENTRY_DEVIATION_TOLERANCE_PCT}% adverse) — the entry was chased.",
                {
                    "entry_deviation_pct": _dec_str(deviation, "0.0001"),
                    "tolerance_pct": str(ENTRY_DEVIATION_TOLERANCE_PCT),
                    "planned_entry": _dec_str(_d(facts.get("planned_entry"))),
                    "entry_price": _dec_str(_d(facts.get("entry_price"))),
                },
            )
        )
    else:
        results.append(
            _rule(
                "ENTRY_WITHIN_PLAN",
                "PASS",
                f"Entry deviation {_fmt_num(deviation)}% vs plan is within the "
                f"{ENTRY_DEVIATION_TOLERANCE_PCT}% adverse tolerance.",
                {
                    "entry_deviation_pct": _dec_str(deviation, "0.0001"),
                    "tolerance_pct": str(ENTRY_DEVIATION_TOLERANCE_PCT),
                },
            )
        )

    # SIZE_WITHIN_PLAN
    actual_risk = _d(facts.get("actual_risk_inr"))
    planned_source = str(facts.get("planned_risk_source") or "")
    if actual_risk is None or planned_risk is None or planned_risk <= 0:
        results.append(
            _rule(
                "SIZE_WITHIN_PLAN",
                "UNKNOWN",
                "Actual or planned risk unavailable; position sizing cannot be judged.",
                {"actual_risk_inr": _money(actual_risk), "planned_risk_inr": _money(planned_risk)},
            )
        )
    elif planned_source != "proposal":
        results.append(
            _rule(
                "SIZE_WITHIN_PLAN",
                "UNKNOWN",
                "No independent proposal plan; planned risk was derived from this trade's own stop, "
                "so size-vs-plan cannot be judged.",
                {"actual_risk_inr": _money(actual_risk), "planned_risk_source": planned_source or None},
            )
        )
    elif actual_risk > planned_risk * SIZE_TOLERANCE_MULTIPLE:
        overshoot_pct = ((actual_risk / planned_risk) - Decimal("1")) * Decimal("100")
        results.append(
            _rule(
                "SIZE_WITHIN_PLAN",
                "FAIL",
                f"Actual risk {_fmt_inr(actual_risk)} was {_fmt_num(overshoot_pct)}% above planned "
                f"{_fmt_inr(planned_risk)} (tolerance {SIZE_TOLERANCE_MULTIPLE}×) — the trade was oversized.",
                {
                    "actual_risk_inr": _money(actual_risk),
                    "planned_risk_inr": _money(planned_risk),
                    "overshoot_pct": _dec_str(overshoot_pct, "0.01"),
                },
            )
        )
    else:
        results.append(
            _rule(
                "SIZE_WITHIN_PLAN",
                "PASS",
                f"Actual risk {_fmt_inr(actual_risk)} is within {SIZE_TOLERANCE_MULTIPLE}× planned "
                f"{_fmt_inr(planned_risk)}.",
                {"actual_risk_inr": _money(actual_risk), "planned_risk_inr": _money(planned_risk)},
            )
        )

    # STOP_RESPECTED
    if planned_risk is None or planned_risk <= 0 or net_pnl is None:
        results.append(
            _rule(
                "STOP_RESPECTED",
                "UNKNOWN",
                "Planned risk unavailable; stop discipline cannot be judged.",
                {"planned_risk_inr": _money(planned_risk), "net_pnl_inr": _money(net_pnl)},
            )
        )
    else:
        loss = -net_pnl if net_pnl < 0 else Decimal("0")
        loss_multiple = (loss / planned_risk).quantize(Decimal("0.0001")) if loss > 0 else Decimal("0")
        evidence = {
            "net_pnl_inr": _money(net_pnl),
            "planned_risk_inr": _money(planned_risk),
            "loss_multiple": _dec_str(loss_multiple, "0.0001"),
            "exit_reason": facts.get("exit_reason"),
        }
        if flags["stop"] or flags["target"] or flags["time"]:
            results.append(
                _rule(
                    "STOP_RESPECTED",
                    "PASS",
                    f"Exit reason ({facts.get('exit_reason')}) shows the planned exit fired; "
                    f"loss was {_fmt_num(loss_multiple)}× planned risk.",
                    evidence,
                )
            )
        elif loss_multiple > STOP_FAIL_MULTIPLE:
            results.append(
                _rule(
                    "STOP_RESPECTED",
                    "FAIL",
                    f"Loss {_fmt_inr(loss)} was {_fmt_num(loss_multiple)}× planned risk "
                    f"{_fmt_inr(planned_risk)} (fail above {STOP_FAIL_MULTIPLE}×) with no stop/target/time "
                    "exit recorded — the stop was not respected.",
                    evidence,
                )
            )
        elif loss_multiple > STOP_LOSS_TOLERANCE_MULTIPLE:
            results.append(
                _rule(
                    "STOP_RESPECTED",
                    "PASS",
                    f"Loss was {_fmt_num(loss_multiple)}× planned risk — above the "
                    f"{STOP_LOSS_TOLERANCE_MULTIPLE}× tolerance but within the {STOP_FAIL_MULTIPLE}× fail "
                    "threshold (gap/slippage overshoot; watch fill quality).",
                    evidence,
                )
            )
        else:
            results.append(
                _rule(
                    "STOP_RESPECTED",
                    "PASS",
                    f"Loss stayed within {STOP_LOSS_TOLERANCE_MULTIPLE}× planned risk "
                    f"({_fmt_num(loss_multiple)}× actual).",
                    evidence,
                )
            )

    # TARGET_DISCIPLINE
    mfe_r = _d(facts.get("mfe_r"))
    planned_rr = _d(facts.get("planned_rr"))
    r_multiple = _d(facts.get("r_multiple"))
    if mfe_r is None or planned_rr is None or r_multiple is None:
        results.append(
            _rule(
                "TARGET_DISCIPLINE",
                "UNKNOWN",
                "Favourable excursion, planned reward-to-risk or realised R unavailable; "
                "target discipline cannot be judged.",
                {
                    "mfe_r": _dec_str(mfe_r, "0.0001"),
                    "planned_rr": _dec_str(planned_rr, "0.0001"),
                    "r_multiple": _dec_str(r_multiple, "0.0001"),
                },
            )
        )
    elif (
        mfe_r >= EARLY_EXIT_MFE_FRACTION * planned_rr
        and r_multiple < EARLY_EXIT_CAPTURE_FRACTION * mfe_r
        and not flags["stop"]
        and not flags["time"]
    ):
        results.append(
            _rule(
                "TARGET_DISCIPLINE",
                "FAIL",
                f"Trade reached {_fmt_num(mfe_r)}R favourable (planned {_fmt_num(planned_rr)}R) but "
                f"exited at {_fmt_num(r_multiple)}R without a stop/time exit — exited early.",
                {
                    "mfe_r": _dec_str(mfe_r, "0.0001"),
                    "planned_rr": _dec_str(planned_rr, "0.0001"),
                    "r_multiple": _dec_str(r_multiple, "0.0001"),
                },
            )
        )
    else:
        results.append(
            _rule(
                "TARGET_DISCIPLINE",
                "PASS",
                f"No early-exit pattern: peak {_fmt_num(mfe_r)}R vs planned {_fmt_num(planned_rr)}R, "
                f"realised {_fmt_num(r_multiple)}R.",
                {
                    "mfe_r": _dec_str(mfe_r, "0.0001"),
                    "planned_rr": _dec_str(planned_rr, "0.0001"),
                    "r_multiple": _dec_str(r_multiple, "0.0001"),
                },
            )
        )

    # TIME_STOP_RESPECTED
    max_holding = _d(facts.get("max_holding_minutes"))
    hold_minutes = _d(facts.get("hold_minutes"))
    if max_holding is None or max_holding <= 0 or hold_minutes is None:
        results.append(
            _rule(
                "TIME_STOP_RESPECTED",
                "UNKNOWN",
                "Maximum holding time or actual holding time unavailable; time-stop discipline cannot be judged.",
                {
                    "max_holding_minutes": _dec_str(max_holding, "0.1"),
                    "hold_minutes": _dec_str(hold_minutes, "0.1"),
                },
            )
        )
    elif hold_minutes <= max_holding * TIME_STOP_TOLERANCE_MULTIPLE or flags["time"]:
        results.append(
            _rule(
                "TIME_STOP_RESPECTED",
                "PASS",
                f"Held {_fmt_num(hold_minutes, 1)} min vs {_fmt_num(max_holding, 0)} min maximum"
                + ("; exit reason shows a time/flatten exit." if flags["time"] else "."),
                {
                    "hold_minutes": _dec_str(hold_minutes, "0.1"),
                    "max_holding_minutes": _dec_str(max_holding, "0.1"),
                    "exit_reason": facts.get("exit_reason"),
                },
            )
        )
    else:
        results.append(
            _rule(
                "TIME_STOP_RESPECTED",
                "FAIL",
                f"Held {_fmt_num(hold_minutes, 1)} min vs {_fmt_num(max_holding, 0)} min maximum "
                f"(tolerance {TIME_STOP_TOLERANCE_MULTIPLE}×) with no time/flatten exit — held past the time stop.",
                {
                    "hold_minutes": _dec_str(hold_minutes, "0.1"),
                    "max_holding_minutes": _dec_str(max_holding, "0.1"),
                },
            )
        )

    # REGIME_ALIGNMENT
    regime = str(facts.get("market_regime") or "").upper()
    eligible_raw = facts.get("eligible_regimes")
    eligible = [str(r).upper() for r in eligible_raw] if isinstance(eligible_raw, (list, tuple)) else None
    if regime in UNJUDGEABLE_REGIMES or not eligible:
        results.append(
            _rule(
                "REGIME_ALIGNMENT",
                "UNKNOWN",
                "Recorded regime or eligible regimes unavailable; regime alignment cannot be judged.",
                {"market_regime": regime or None, "eligible_regimes": eligible},
            )
        )
    elif regime in eligible:
        results.append(
            _rule(
                "REGIME_ALIGNMENT",
                "PASS",
                f"Regime {regime} is eligible for this strategy ({', '.join(eligible)}).",
                {"market_regime": regime, "eligible_regimes": eligible},
            )
        )
    else:
        results.append(
            _rule(
                "REGIME_ALIGNMENT",
                "FAIL",
                f"Traded in regime {regime}, but this strategy is eligible only in {', '.join(eligible)}.",
                {"market_regime": regime, "eligible_regimes": eligible},
            )
        )

    # COST_DRAG
    cost_total = _d(facts.get("cost_total_inr"))
    if cost_total is None:
        charges = _d(facts.get("charges_inr"))
        slippage = _d(facts.get("slippage_vs_mid_inr"))
        if slippage is None:
            slippage = _d(facts.get("slippage_inr"))
        if charges is not None and slippage is not None:
            cost_total = charges + abs(slippage)
    if cost_total is None or planned_risk is None or planned_risk <= 0:
        results.append(
            _rule(
                "COST_DRAG",
                "UNKNOWN",
                "Costs or planned risk unavailable; cost drag cannot be judged.",
                {"cost_total_inr": _money(cost_total), "planned_risk_inr": _money(planned_risk)},
            )
        )
    else:
        cost_fraction = cost_total / planned_risk
        cost_pct = (cost_fraction * Decimal("100")).quantize(Decimal("0.01"))
        evidence = {
            "cost_total_inr": _money(cost_total),
            "planned_risk_inr": _money(planned_risk),
            "cost_pct_of_risk": _dec_str(cost_pct, "0.01"),
        }
        if cost_fraction <= COST_DRAG_MAX_FRACTION:
            results.append(
                _rule(
                    "COST_DRAG",
                    "PASS",
                    f"Charges + slippage {_fmt_inr(cost_total)} were {_fmt_num(cost_pct)}% of planned risk "
                    f"(limit {COST_DRAG_MAX_FRACTION * 100}%).",
                    evidence,
                )
            )
        else:
            results.append(
                _rule(
                    "COST_DRAG",
                    "FAIL",
                    f"Charges + slippage {_fmt_inr(cost_total)} were {_fmt_num(cost_pct)}% of planned risk "
                    f"(limit {COST_DRAG_MAX_FRACTION * 100}%) — costs are eating the edge.",
                    evidence,
                )
            )

    return results


def derive_tags(rule_results: Sequence[Mapping[str, Any]], facts: Mapping[str, Any]) -> list[str]:
    """Mistake tags from failed rules, ordered by severity.

    ["NONE"] only when every rule could be judged and none failed; [] when
    nothing failed but some rules are UNKNOWN (tags not fully known).
    """
    del facts  # tags derive from rule outcomes; facts kept for signature stability
    failed = {
        RULE_TO_TAG[str(r.get("rule"))]
        for r in rule_results
        if r.get("status") == "FAIL" and str(r.get("rule")) in RULE_TO_TAG
    }
    if failed:
        return [tag for tag in TAG_SEVERITY_ORDER if tag in failed]
    if any(r.get("status") == "UNKNOWN" for r in rule_results):
        return []
    return ["NONE"]


def tags_known(rule_results: Sequence[Mapping[str, Any]]) -> bool:
    """False only when no rule failed but some could not be judged."""
    has_fail = any(r.get("status") == "FAIL" for r in rule_results)
    has_unknown = any(r.get("status") == "UNKNOWN" for r in rule_results)
    return has_fail or not has_unknown


def deterministic_next_action(tags: list[str], facts: Mapping[str, Any]) -> str:
    """One concrete corrective action for the most severe tag."""
    if tags == ["NONE"]:
        return "Repeat this process: plan adherence was clean; keep size and rules unchanged."
    if not tags:
        return (
            "Not enough recorded plan data to judge adherence — make sure proposals and positions "
            "are linked so planned entry, stop and risk are captured for the next review."
        )
    top = next((tag for tag in TAG_SEVERITY_ORDER if tag in tags), tags[0])
    planned_risk = _d(facts.get("planned_risk_inr"))
    net_pnl = _d(facts.get("net_pnl_inr"))
    if top == "STOP_NOT_RESPECTED":
        loss = -net_pnl if net_pnl is not None and net_pnl < 0 else None
        multiple = _d(facts.get("r_multiple"))
        multiple_text = f" ({_fmt_num(abs(multiple))}× planned risk)" if multiple is not None else ""
        return (
            f"Respect the stop: this trade lost {_fmt_inr(loss)} vs {_fmt_inr(planned_risk)} planned risk"
            f"{multiple_text}. Keep a broker stop-loss order live from entry and exit immediately when "
            "it triggers — no discretionary holds past the stop."
        )
    if top == "OVERSIZED":
        actual = _d(facts.get("actual_risk_inr"))
        overshoot = ""
        if actual is not None and planned_risk:
            overshoot = f" ({_fmt_num(((actual / planned_risk) - Decimal('1')) * Decimal('100'))}% over)"
        return (
            f"Cut size to plan: actual risk {_fmt_inr(actual)} exceeded planned {_fmt_inr(planned_risk)}"
            f"{overshoot}. Before ordering, size so |entry − stop| × quantity ≤ planned risk."
        )
    if top == "CHASED_ENTRY":
        deviation = _d(facts.get("entry_deviation_pct"))
        return (
            f"Cap entry deviation at {ENTRY_DEVIATION_TOLERANCE_PCT}%: this fill was "
            f"{_fmt_num(deviation)}% worse than the planned {_fmt_inr(_d(facts.get('planned_entry')))}. "
            "Use a limit order at the planned price and skip the trade if price runs away."
        )
    if top == "TRADED_AGAINST_REGIME":
        eligible = facts.get("eligible_regimes")
        eligible_text = (
            ", ".join(str(r) for r in eligible) if isinstance(eligible, (list, tuple)) else "its eligible regimes"
        )
        return (
            f"Skip {facts.get('strategy_code') or 'this setup'} in {facts.get('market_regime') or 'this regime'}: "
            f"it is eligible only in {eligible_text}. Check the regime filter before entry."
        )
    if top == "HELD_PAST_TIME_STOP":
        return (
            f"Exit by the time stop: held {_fmt_num(_d(facts.get('hold_minutes')), 1)} min vs "
            f"{_fmt_num(_d(facts.get('max_holding_minutes')), 0)} min maximum. Set a hard exit alarm "
            "at the maximum holding time."
        )
    if top == "EARLY_EXIT":
        return (
            f"Let winners run to plan: the trade reached {_fmt_num(_d(facts.get('mfe_r')))}R but exited "
            f"at {_fmt_num(_d(facts.get('r_multiple')))}R vs a {_fmt_num(_d(facts.get('planned_rr')))}R "
            "target. Hold to target or trail the stop instead of exiting early."
        )
    if top == "COST_DRAG_HIGH":
        cost = _d(facts.get("cost_total_inr"))
        pct = ""
        if cost is not None and planned_risk:
            pct = f" ({_fmt_num((cost / planned_risk) * Decimal('100'))}% of planned risk)"
        return (
            f"Reduce cost drag: charges + slippage {_fmt_inr(cost)}{pct}. Prefer fewer, higher-R setups "
            "in liquid strikes and use limit orders to improve fills."
        )
    return "Review the failed rule checks above and tighten the weakest part of the process before the next trade."


# ------------------------------------------------------------------- reviews


async def _load_journal(db: AsyncSession, *, user_id: uuid.UUID, journal_id: uuid.UUID | str) -> TradeJournal:
    parsed = _parse_uuid(journal_id)
    if parsed is None:
        raise NotFoundError("TradeJournal", str(journal_id))
    journal = await db.scalar(select(TradeJournal).where(TradeJournal.id == parsed, TradeJournal.user_id == user_id))
    if journal is None:
        raise NotFoundError("TradeJournal", str(journal_id))
    return journal


async def get_journal_detail(db: AsyncSession, *, user_id: uuid.UUID, journal_id: uuid.UUID | str) -> dict[str, Any]:
    """Journal entry plus assembled plan-vs-actual context (no generation)."""
    journal = await _load_journal(db, user_id=user_id, journal_id=journal_id)
    context = await assemble_trade_context(db, journal)
    return {
        "journal": context["journal"],
        "logical_trade": context["logical_trade"],
        "facts": context["facts"],
        "match_quality": context["match_quality"],
        "data_gaps": context["data_gaps"],
    }


async def get_cached_review(db: AsyncSession, journal_id: uuid.UUID) -> TradeReview | None:
    return await db.scalar(select(TradeReview).where(TradeReview.journal_id == journal_id))


def serialize_review(review: TradeReview, *, cached: bool = False) -> dict[str, Any]:
    metrics = review.metrics or {}
    return {
        "id": str(review.id),
        "journal_id": str(review.journal_id),
        "user_id": str(review.user_id),
        "status": review.status,
        "tags": list(review.tags or []),
        "tags_known": bool(metrics.get("tags_known", True)),
        "narrative": review.narrative,
        "observations": list(metrics.get("narrative_observations") or []),
        "next_action": review.next_action,
        "grounding_status": review.grounding_status,
        "model_id": review.model_id,
        "prompt_version": review.prompt_version,
        "generated_at": review.generated_at.isoformat() if review.generated_at else None,
        "cached": cached,
        "metrics": {
            "facts": metrics.get("facts") or {},
            "rules": metrics.get("rules") or [],
            "logical_trade": metrics.get("logical_trade") or {},
            "data_gaps": metrics.get("data_gaps") or [],
            "match_quality": metrics.get("match_quality"),
            "grounding": metrics.get("grounding") or {},
        },
    }


async def get_review_for_journal(
    db: AsyncSession, *, user_id: uuid.UUID, journal_id: uuid.UUID | str
) -> dict[str, Any] | None:
    journal = await _load_journal(db, user_id=user_id, journal_id=journal_id)
    review = await get_cached_review(db, journal.id)
    return serialize_review(review, cached=True) if review is not None else None


def _parse_nim_review(parsed: Mapping[str, Any]) -> tuple[str, list[str], str] | None:
    summary = parsed.get("summary")
    next_action = parsed.get("next_action")
    observations_raw = parsed.get("observations")
    if not isinstance(summary, str) or not summary.strip():
        return None
    if not isinstance(next_action, str) or not next_action.strip():
        return None
    observations: list[str] = []
    if isinstance(observations_raw, list):
        observations = [str(o).strip() for o in observations_raw if isinstance(o, str) and str(o).strip()][:4]
    return summary.strip()[:1600], observations, next_action.strip()[:600]


async def generate_trade_review(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    journal_id: uuid.UUID | str,
    regenerate: bool = False,
    with_narrative: bool = True,
    nim_client: Any | None = None,
) -> dict[str, Any]:
    """Generate (or return the cached) coach review for one journal entry.

    NIM failure or ungrounded NIM numbers degrade to the deterministic
    review — narrative is never fabricated.
    """
    journal = await _load_journal(db, user_id=user_id, journal_id=journal_id)
    existing = await get_cached_review(db, journal.id)
    if existing is not None and not regenerate:
        skipped_narrative = bool((existing.metrics or {}).get("narrative_skipped"))
        if not (with_narrative and skipped_narrative):
            return serialize_review(existing, cached=True)

    context = await assemble_trade_context(db, journal)
    numeric_facts: dict[str, Any] = context["numeric_facts"]
    rule_results = evaluate_rules(numeric_facts)
    tags = derive_tags(rule_results, numeric_facts)
    known = tags_known(rule_results)
    next_action = deterministic_next_action(tags, numeric_facts)

    status = "DEGRADED"
    narrative: str | None = None
    observations: list[str] = []
    grounding_status = "NOT_CHECKED"
    grounding_meta: dict[str, Any] = {}
    model_id: str | None = None
    narrative_skipped = not with_narrative

    if with_narrative:
        # Derived fractions let percent citations ground even when the
        # percent value itself is a small integer (excluded from the
        # grounding allowed-set by design): "2%" matches 0.02 × 100.
        deviation_pct = _d(numeric_facts.get("entry_deviation_pct"))
        planned_risk = _d(numeric_facts.get("planned_risk_inr"))
        cost_total = _d(numeric_facts.get("cost_total_inr"))
        net_pnl = _d(numeric_facts.get("net_pnl_inr"))
        payload = {
            "trade_facts": context["facts"],
            "derived_ratios": {
                "entry_deviation_fraction": (
                    _dec_str(deviation_pct / Decimal("100"), "0.000001") if deviation_pct is not None else None
                ),
                "cost_fraction_of_planned_risk": (
                    _dec_str(cost_total / planned_risk, "0.000001") if cost_total is not None and planned_risk else None
                ),
                "loss_multiple_of_planned_risk": (
                    _dec_str(-net_pnl / planned_risk, "0.0001")
                    if net_pnl is not None and net_pnl < 0 and planned_risk
                    else None
                ),
                # Loss magnitude so "lost ₹640" citations ground against
                # the recorded −640 net P&L.
                "loss_inr": _money(-net_pnl) if net_pnl is not None and net_pnl < 0 else None,
            },
            "rule_checks": rule_results,
            "mistake_tags": tags,
            "logical_trade": context["logical_trade"],
            "data_gaps": context["data_gaps"],
        }
        try:
            resolved_model, temperature, max_tokens, timeout_seconds = await resolve_model_profile_full(
                db, ModelProfile.FAST_ANALYTICAL
            )
            model_id = resolved_model or None
            client = nim_client if nim_client is not None else NvidiaNIMClient()
            if nim_client is None and not client.is_configured():
                raise NIMUnavailableError("NVIDIA_API_KEY is not configured", code="NIM_NOT_CONFIGURED")
            result = await client.chat_completion(
                profile=ModelProfile.FAST_ANALYTICAL,
                model_id=resolved_model,
                system_prompt=_COACH_SYSTEM_PROMPT,
                user_payload=payload,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout_seconds=float(timeout_seconds),
            )
            model_id = result.model_id or model_id
            parsed_review = _parse_nim_review(result.parsed_json or {})
            if parsed_review is None:
                grounding_meta = {"error": "NIM response did not match the coach JSON contract."}
            else:
                summary, nim_observations, nim_next_action = parsed_review
                allowed = collect_numeric_values(payload)
                texts = [summary, *nim_observations, nim_next_action]
                claims_total = 0
                ungrounded_raw: list[str] = []
                combined_status = "GROUNDED"
                for text in texts:
                    assessment = assess_text_grounding(text, allowed)
                    claims_total += len(assessment.claims)
                    ungrounded_raw.extend(claim.raw for claim in assessment.ungrounded)
                if ungrounded_raw:
                    combined_status = (
                        "UNGROUNDED" if len(ungrounded_raw) == claims_total and claims_total else "PARTIAL"
                    )
                grounding_status = combined_status
                grounding_meta = {
                    "numeric_claim_count": claims_total,
                    "ungrounded_numbers": ungrounded_raw[:20],
                }
                if not ungrounded_raw:
                    observations = nim_observations
                    narrative = summary
                    if observations:
                        narrative = summary + "\n\n" + "\n".join(f"- {item}" for item in observations)
                    next_action = nim_next_action
                    status = "COMPLETED"
                else:
                    logger.warning(
                        "coach_narrative_suppressed_ungrounded",
                        journal_id=str(journal.id),
                        ungrounded=ungrounded_raw[:5],
                    )
        except NIMUnavailableError as exc:
            grounding_meta = {"error": f"NIM unavailable: {exc.code}"}
            logger.info("coach_review_degraded", journal_id=str(journal.id), code=exc.code)
        except Exception as exc:  # defensive: coaching must never break the journal
            grounding_meta = {"error": f"Narrative generation failed: {type(exc).__name__}"}
            logger.warning("coach_review_degraded_unexpected", journal_id=str(journal.id), error=str(exc))

    metrics = {
        "facts": context["facts"],
        "rules": rule_results,
        "logical_trade": context["logical_trade"],
        "data_gaps": context["data_gaps"],
        "match_quality": context["match_quality"],
        "tags_known": known,
        "narrative_observations": observations,
        "narrative_skipped": narrative_skipped,
        "grounding": grounding_meta,
    }
    generated_at = utc_now()
    if existing is None:
        existing = TradeReview(journal_id=journal.id, user_id=user_id)
        db.add(existing)
    existing.status = status
    existing.metrics = metrics
    existing.tags = tags
    existing.narrative = narrative
    existing.next_action = next_action
    existing.grounding_status = grounding_status
    existing.model_id = model_id
    existing.prompt_version = PROMPT_VERSION
    existing.generated_at = generated_at
    await db.commit()
    await db.refresh(existing)
    return serialize_review(existing, cached=False)


# -------------------------------------------------------------------- weekly


def _week_start(value: datetime) -> str:
    day = value.date()
    return (day - timedelta(days=day.weekday())).isoformat()


async def build_weekly_coach_report(db: AsyncSession, *, user_id: uuid.UUID, days: int = 28) -> dict[str, Any]:
    """Aggregate deterministic coach reviews over a trailing window."""
    days = max(1, min(int(days), 365))
    cutoff = utc_now() - timedelta(days=days)
    rows = list(
        (
            await db.scalars(
                select(TradeJournal)
                .where(TradeJournal.user_id == user_id)
                .where(TradeJournal.outcome_status.in_(CLOSED_OUTCOMES))
                .order_by(TradeJournal.created_at.asc())
                .limit(2000)
            )
        ).all()
    )
    in_window: list[TradeJournal] = []
    for row in rows:
        stamp = _aware(row.exit_ts) or _aware(row.created_at)
        if stamp is not None and stamp >= cutoff:
            in_window.append(row)
    logical_trades = group_logical_journal_trades(in_window)

    habit_acc: dict[str, dict[str, Any]] = {}
    setup_acc: dict[str, dict[str, Any]] = {}
    trend_acc: dict[str, dict[str, int]] = {}
    total_pass = 0
    total_fail = 0
    total_net = Decimal("0.00")
    total_r = Decimal("0")
    total_r_known = 0
    reviewed = 0

    for trade in logical_trades:
        legs: list[TradeJournal] = trade["legs"]
        if not legs:
            continue
        head = legs[0]
        review = await get_cached_review(db, head.id)
        if review is None:
            generated = await generate_trade_review(db, user_id=user_id, journal_id=head.id, with_narrative=False)
            metrics = generated.get("metrics") or {}
            tags = generated.get("tags") or []
            facts = metrics.get("facts") or {}
            rules = metrics.get("rules") or []
        else:
            metrics = review.metrics or {}
            tags = list(review.tags or [])
            facts = metrics.get("facts") or {}
            rules = metrics.get("rules") or []
        reviewed += 1

        net_pnl = _d(trade.get("net_pnl_inr")) or Decimal("0.00")
        r_multiple = _d(facts.get("r_multiple"))
        total_net += net_pnl
        if r_multiple is not None:
            total_r += r_multiple
            total_r_known += 1

        for tag in tags:
            if tag == "NONE":
                continue
            acc = habit_acc.setdefault(
                tag,
                {
                    "tag": tag,
                    "trades": 0,
                    "total_r": Decimal("0"),
                    "r_known_trades": 0,
                    "total_pnl_inr": Decimal("0.00"),
                    "avoidable_cost_inr": Decimal("0.00"),
                },
            )
            acc["trades"] += 1
            acc["total_pnl_inr"] += net_pnl
            if net_pnl < 0:
                acc["avoidable_cost_inr"] += -net_pnl
            if r_multiple is not None:
                acc["total_r"] += r_multiple
                acc["r_known_trades"] += 1

        strategy_code = str(trade.get("strategy_code") or "UNKNOWN").upper()
        setup = setup_acc.setdefault(
            strategy_code,
            {
                "strategy_code": strategy_code,
                "n": 0,
                "wins": 0,
                "net_pnl_inr": Decimal("0.00"),
                "total_r": Decimal("0"),
                "r_known_trades": 0,
            },
        )
        setup["n"] += 1
        if net_pnl > 0:
            setup["wins"] += 1
        setup["net_pnl_inr"] += net_pnl
        if r_multiple is not None:
            setup["total_r"] += r_multiple
            setup["r_known_trades"] += 1

        exit_stamp = _aware(trade.get("exit_ts")) or _aware(head.created_at)
        if exit_stamp is not None:
            bucket = trend_acc.setdefault(_week_start(exit_stamp), {"trades": 0, "pass": 0, "fail": 0, "unknown": 0})
            bucket["trades"] += 1
            for rule in rules:
                if rule.get("status") == "PASS":
                    bucket["pass"] += 1
                elif rule.get("status") == "FAIL":
                    bucket["fail"] += 1
                else:
                    bucket["unknown"] += 1
        for rule in rules:
            if rule.get("status") == "PASS":
                total_pass += 1
            elif rule.get("status") == "FAIL":
                total_fail += 1

    def _rate(pass_count: int, fail_count: int) -> float | None:
        denom = pass_count + fail_count
        return round(pass_count / denom, 4) if denom > 0 else None

    costliest_habits = [
        {
            "tag": acc["tag"],
            "trades": acc["trades"],
            "total_r": _dec_str(acc["total_r"], "0.0001") if acc["r_known_trades"] else None,
            "r_known_trades": acc["r_known_trades"],
            "total_pnl_inr": _money(acc["total_pnl_inr"]),
            "avoidable_cost_inr": _money(acc["avoidable_cost_inr"]),
        }
        for acc in sorted(
            habit_acc.values(),
            key=lambda a: (a["avoidable_cost_inr"], a["trades"]),
            reverse=True,
        )
    ]
    per_setup = [
        {
            "strategy_code": acc["strategy_code"],
            "n": acc["n"],
            "wins": acc["wins"],
            "win_rate": round(acc["wins"] / acc["n"], 4) if acc["n"] else None,
            "expectancy_inr": _money(
                (acc["net_pnl_inr"] / Decimal(acc["n"])).quantize(Decimal("0.01")) if acc["n"] else None
            ),
            "net_pnl_inr": _money(acc["net_pnl_inr"]),
            "avg_r": (
                _dec_str((acc["total_r"] / Decimal(acc["r_known_trades"])).quantize(Decimal("0.0001")), "0.0001")
                if acc["r_known_trades"]
                else None
            ),
            "r_known_trades": acc["r_known_trades"],
        }
        for acc in sorted(setup_acc.values(), key=lambda a: a["strategy_code"])
    ]
    adherence_trend = [
        {
            "week_start": week,
            "trades": bucket["trades"],
            "pass_count": bucket["pass"],
            "fail_count": bucket["fail"],
            "unknown_count": bucket["unknown"],
            "pass_rate": _rate(bucket["pass"], bucket["fail"]),
        }
        for week, bucket in sorted(trend_acc.items())
    ]

    return {
        "days": days,
        "generated_at": utc_now().isoformat(),
        "headline": {
            "trades_reviewed": reviewed,
            "overall_pass_rate": _rate(total_pass, total_fail),
            "pass_count": total_pass,
            "fail_count": total_fail,
            "net_pnl_inr": _money(total_net),
            "total_r": _dec_str(total_r, "0.0001") if total_r_known else None,
            "r_known_trades": total_r_known,
        },
        "costliest_habits": costliest_habits,
        "per_setup": per_setup,
        "adherence_trend": adherence_trend,
    }
