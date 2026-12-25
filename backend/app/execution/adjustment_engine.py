"""Phase 6 Adjustment Engine: rule-based condor/spread management, backtest gate & pre-approved proposals."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter
from app.core.config import TradingMode, get_settings
from app.core.exceptions import NotFoundError, SafetyViolationError
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.execution.approval_service import ProposalApprovalService
from app.greeks.bsm import compute_option_greeks
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument, OptionChainSnapshot
from app.models.paper import PaperAccount, PaperPosition
from app.models.trading import Position, TradeProposal
from app.models.user import SystemSetting
from app.risk.exit_discipline import evaluate_premium_exit_discipline

logger = get_logger(__name__)

ADJUSTMENT_RULES_CATALOG: dict[str, dict[str, str]] = {
    "ROLL_TESTED_SIDE": {
        "trigger": "SHORT_STRIKE_TOUCH or SHORT_LEG_DELTA > 0.30",
        "action": "Close tested short leg and re-sell further OTM wing on the same expiry.",
    },
    "DELTA_BREACH_HEDGE": {
        "trigger": "SHORT_LEG_DELTA > 0.30",
        "action": "Add protective debit spread / wing against directional breach.",
    },
    "TWO_X_CREDIT_LOSS": {
        "trigger": "Basket net MTM <= -1.0x net entry credit",
        "action": "Submit full marketable-limit closing basket immediately.",
    },
}


async def assert_adjustment_backtested(db: AsyncSession, *, rule_code: str) -> dict[str, Any]:
    """Ensure every live adjustment rule has recorded backtest validation evidence before live use."""
    code = rule_code.strip().upper()
    row = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == "adjustment_rule_backtests"))
    evidence_map = dict((row.setting_value or {}) if row else {})
    entry = evidence_map.get(code)
    if not isinstance(entry, dict) or not entry.get("backtest_passed"):
        raise SafetyViolationError(
            f"Adjustment rule {code} lacks recorded backtest validation before live use.",
            code="ADJUSTMENT_NOT_BACKTESTED",
        )
    return entry


def _snapshot_marks(snap: OptionChainSnapshot) -> dict[tuple[Decimal, str], Decimal]:
    """Extract {(strike, option_type): ltp} from a recorded chain snapshot."""
    marks: dict[tuple[Decimal, str], Decimal] = {}
    payload = snap.chain_payload or {}
    for row in payload.get("strikes") or []:
        if not isinstance(row, dict):
            continue
        raw_strike = row.get("strike_price", row.get("strike"))
        if raw_strike is None:
            continue
        try:
            strike = Decimal(str(raw_strike))
        except Exception as exc:
            logger.debug("snapshot_mark_strike_parse_failed", error=str(exc))
            continue
        for opt in ("CE", "PE"):
            leg = row.get(opt)
            if isinstance(leg, dict) and leg.get("ltp") is not None:
                try:
                    ltp = Decimal(str(leg["ltp"]))
                except Exception as exc:
                    logger.debug("snapshot_mark_ltp_parse_failed", error=str(exc))
                    continue
                if ltp > Decimal("0"):
                    marks[(strike, opt)] = ltp
    return marks


def _replay_condor_session(
    session_snaps: list[OptionChainSnapshot], *, rule_code: str, lot_size: int = 65
) -> tuple[Decimal, Decimal] | None:
    """Replay one recorded session: ATM iron condor, unadjusted vs rule-managed.

    Returns (unadjusted_pnl_inr, adjusted_pnl_inr) net of estimated
    charges, or None when the session lacks usable marks. All prices
    come from recorded snapshots — no synthetic shocks (H-12).
    """
    from app.backtesting.charges import calculate_option_trade_charges

    if len(session_snaps) < 5:
        return None
    entry = session_snaps[0]
    entry_marks = _snapshot_marks(entry)
    strikes = sorted({k for (k, _o) in entry_marks})
    if len(strikes) < 13:
        return None
    atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - entry.spot_price))
    if atm_idx < 6 or atm_idx > len(strikes) - 7:
        return None
    short_ce_k, long_ce_k = strikes[atm_idx + 3], strikes[atm_idx + 6]
    short_pe_k, long_pe_k = strikes[atm_idx - 3], strikes[atm_idx - 6]
    needed = [(short_ce_k, "CE"), (long_ce_k, "CE"), (short_pe_k, "PE"), (long_pe_k, "PE")]
    if any(k not in entry_marks for k in needed):
        return None

    def _charges(side: str, price: Decimal) -> Decimal:
        return calculate_option_trade_charges(side=side, price=price, quantity=lot_size).total_charges_inr

    entry_credit_pts = (
        entry_marks[(short_ce_k, "CE")]
        + entry_marks[(short_pe_k, "PE")]
        - entry_marks[(long_ce_k, "CE")]
        - entry_marks[(long_pe_k, "PE")]
    )
    if entry_credit_pts <= Decimal("0"):
        return None
    entry_charges = sum(
        _charges("SELL" if i < 2 else "BUY", entry_marks[k]) for i, k in enumerate(needed)
    )

    # Position state: list of (strike, opt, side, entry_mark)
    def _close_cost(marks: dict[tuple[Decimal, str], Decimal], legs: list[tuple[Decimal, str, str]]) -> Decimal | None:
        total = Decimal("0")
        for strike, opt, side in legs:
            mark = marks.get((strike, opt))
            if mark is None:
                return None
            total += mark if side == "SELL" else -mark
        return total

    base_legs: list[tuple[Decimal, str, str]] = [
        (short_ce_k, "CE", "SELL"),
        (long_ce_k, "CE", "BUY"),
        (short_pe_k, "PE", "SELL"),
        (long_pe_k, "PE", "BUY"),
    ]

    def _exit_charges(marks: dict[tuple[Decimal, str], Decimal], legs: list[tuple[Decimal, str, str]]) -> Decimal:
        total = Decimal("0")
        for strike, opt, side in legs:
            mark = marks.get((strike, opt))
            if mark is not None:
                total += _charges("BUY" if side == "SELL" else "SELL", mark)
        return total

    last_marks = _snapshot_marks(session_snaps[-1])
    final_cost = _close_cost(last_marks, base_legs)
    if final_cost is None:
        return None
    unadjusted = (
        (entry_credit_pts - final_cost) * Decimal(lot_size) - entry_charges - _exit_charges(last_marks, base_legs)
    )

    # Rule-managed path
    legs = list(base_legs)
    realized_pts = Decimal("0")
    extra_charges = Decimal("0")
    adjusted: Decimal | None = None
    rolled = False
    hedged = False
    for snap in session_snaps[1:]:
        marks = _snapshot_marks(snap)
        cost = _close_cost(marks, legs)
        if cost is None:
            continue
        mtm_pts = realized_pts + (entry_credit_pts - cost) if not rolled else realized_pts - cost
        if rule_code == "TWO_X_CREDIT_LOSS":
            if mtm_pts <= -entry_credit_pts:
                adjusted = mtm_pts * Decimal(lot_size) - entry_charges - extra_charges - _exit_charges(marks, legs)
                break
        elif rule_code == "ROLL_TESTED_SIDE" and not rolled:
            tested: tuple[Decimal, str] | None = None
            if snap.spot_price >= short_ce_k:
                tested = (short_ce_k, "CE")
            elif snap.spot_price <= short_pe_k:
                tested = (short_pe_k, "PE")
            if tested is not None:
                t_strike, t_opt = tested
                idx = strikes.index(t_strike)
                new_idx = idx + 2 if t_opt == "CE" else idx - 2
                if 0 <= new_idx < len(strikes):
                    new_strike = strikes[new_idx]
                    buyback = marks.get((t_strike, t_opt))
                    new_mark = marks.get((new_strike, t_opt))
                    entry_mark = entry_marks[(t_strike, t_opt)]
                    if buyback is not None and new_mark is not None:
                        realized_pts += entry_mark - buyback + new_mark
                        extra_charges += _charges("BUY", buyback) + _charges("SELL", new_mark)
                        legs = [
                            (new_strike, t_opt, "SELL") if (k, o, sd) == (t_strike, t_opt, "SELL") else (k, o, sd)
                            for (k, o, sd) in legs
                        ]
                        rolled = True
                        entry_credit_pts = Decimal("0")
        elif rule_code == "DELTA_BREACH_HEDGE" and not hedged:
            near_ce = short_ce_k > Decimal("0") and abs(snap.spot_price - short_ce_k) / short_ce_k <= Decimal("0.003")
            near_pe = short_pe_k > Decimal("0") and abs(snap.spot_price - short_pe_k) / short_pe_k <= Decimal("0.003")
            if near_ce or near_pe:
                t_opt = "CE" if near_ce else "PE"
                t_strike = short_ce_k if near_ce else short_pe_k
                idx = strikes.index(t_strike)
                hedge_idx = idx + 1 if t_opt == "CE" else idx - 1
                if 0 <= hedge_idx < len(strikes):
                    hedge_strike = strikes[hedge_idx]
                    hedge_mark = marks.get((hedge_strike, t_opt))
                    if hedge_mark is not None:
                        legs.append((hedge_strike, t_opt, "BUY"))
                        realized_pts -= hedge_mark
                        extra_charges += _charges("BUY", hedge_mark)
                        hedged = True
    if adjusted is None:
        final_cost_adj = _close_cost(last_marks, legs)
        if final_cost_adj is None:
            return None
        base_credit = entry_credit_pts if not rolled else Decimal("0")
        adjusted = (
            (realized_pts + base_credit - final_cost_adj) * Decimal(lot_size)
            - entry_charges
            - extra_charges
            - _exit_charges(last_marks, legs)
        )
    return unadjusted.quantize(Decimal("0.01")), adjusted.quantize(Decimal("0.01"))


async def backtest_adjustment_rule(
    db: AsyncSession,
    *,
    rule_code: str,
    underlying_name: str = "NIFTY",
    actor_user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Validate an adjustment rule by replaying recorded option-chain snapshots.

    Honest evidence only (H-12): sessions are replayed from recorded
    marks; with fewer than 10 replayable sessions the rule does NOT
    pass. There is no synthetic fallback.
    """
    code = rule_code.strip().upper()
    if code not in ADJUSTMENT_RULES_CATALOG:
        raise NotFoundError("AdjustmentRule", code)

    snaps = list(
        (
            await db.scalars(
                select(OptionChainSnapshot)
                .where(OptionChainSnapshot.underlying_name == underlying_name.strip().upper())
                .order_by(OptionChainSnapshot.snapshot_ts.asc())
                .limit(5000)
            )
        ).all()
    )
    sessions: dict[tuple[date, date], list[OptionChainSnapshot]] = {}
    for snap in snaps:
        session_date = snap.snapshot_ts.astimezone(IST).date()
        sessions.setdefault((snap.expiry_date, session_date), []).append(snap)

    unadjusted_losses: list[Decimal] = []
    adjusted_losses: list[Decimal] = []
    for _key, session_snaps in sorted(sessions.items()):
        replayed = _replay_condor_session(session_snaps, rule_code=code)
        if replayed is None:
            continue
        unadjusted_losses.append(replayed[0])
        adjusted_losses.append(replayed[1])

    sample_count = len(unadjusted_losses)
    min_sessions = 10
    if sample_count >= min_sessions:
        unadj_exp = (sum(unadjusted_losses) / Decimal(sample_count)).quantize(Decimal("0.01"))
        adj_exp = (sum(adjusted_losses) / Decimal(sample_count)).quantize(Decimal("0.01"))
        unadj_worst = min(unadjusted_losses)
        adj_worst = min(adjusted_losses)
        passed = adj_exp > unadj_exp and adj_worst >= unadj_worst
        data_source = "RECORDED_OPTION_CHAIN_SNAPSHOTS"
    else:
        unadj_exp = adj_exp = unadj_worst = adj_worst = Decimal("0.00")
        passed = False
        data_source = "INSUFFICIENT_RECORDED_SNAPSHOTS"

    record = {
        "rule_code": code,
        "underlying_name": underlying_name.strip().upper(),
        "data_source": data_source,
        "sample_count": sample_count,
        "min_sessions_required": min_sessions,
        "unadjusted_expectancy_inr": float(unadj_exp),
        "adjusted_expectancy_inr": float(adj_exp),
        "unadjusted_worst_loss_inr": float(unadj_worst),
        "adjusted_worst_loss_inr": float(adj_worst),
        "backtest_passed": passed,
        "validated_at": utc_now().isoformat(),
    }

    row = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == "adjustment_rule_backtests"))
    if row is None:
        db.add(
            SystemSetting(
                setting_key="adjustment_rule_backtests",
                setting_value={code: record},
                description="Backtest validation evidence for automated position adjustment rules",
                updated_by=actor_user_id,
                last_changed_at=utc_now(),
            )
        )
    else:
        payload = dict(row.setting_value or {})
        payload[code] = record
        row.setting_value = payload
        row.updated_by = actor_user_id
        row.last_changed_at = utc_now()

    await record_audit_log(
        db,
        action="ADJUSTMENT_RULE_BACKTESTED",
        resource_type="adjustment_rule",
        actor_user_id=actor_user_id,
        resource_id=code,
        details=record,
    )
    await db.commit()
    return record


async def scan_adjustment_candidates(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    user_id: uuid.UUID,
    execution_mode: str | None = None,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Scan open PAPER/LIVE option baskets and identify triggered rule-based adjustments."""
    settings = get_settings()
    mode_key = (execution_mode or ("LIVE" if settings.trading_mode.value.startswith("LIVE") else "PAPER")).upper()
    now = now_utc or utc_now()
    now_ist = now.astimezone(IST)
    today_ist = now_ist.date()
    mkt = MarketDataService(broker)

    groups: dict[str, list[Any]] = {}
    if mode_key == "LIVE":
        live_rows = list(
            (
                await db.scalars(
                    select(Position).where(Position.user_id == user_id, Position.status == "OPEN")
                )
            ).all()
        )
        for p in live_rows:
            if p.basket_id is not None:
                groups.setdefault(str(p.basket_id), []).append(p)
    else:
        acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
        if acc is not None:
            p_rows = list(
                (
                    await db.scalars(
                        select(PaperPosition).where(
                            PaperPosition.paper_account_id == acc.id, PaperPosition.status == "OPEN"
                        )
                    )
                ).all()
            )
            for pp in p_rows:
                if pp.basket_id is not None:
                    groups.setdefault(str(pp.basket_id), []).append(pp)

    out: list[dict[str, Any]] = []
    spot_cache: dict[str, Decimal] = {}
    for b_id, legs in groups.items():
        if not legs:
            continue
        short_legs = [lg for lg in legs if str(lg.side).upper() == "SELL"]
        if not short_legs:
            continue

        entry_credit = sum(
            (
                Decimal(str(lg.average_entry_price)) * Decimal(lg.quantity)
                * (Decimal("1") if str(lg.side).upper() == "SELL" else Decimal("-1"))
                for lg in legs
            ),
            Decimal("0.00"),
        )
        net_mtm = sum((Decimal(str(lg.unrealized_pnl_inr)) for lg in legs), Decimal("0.00"))
        if entry_credit <= Decimal("0.00"):
            continue

        max_short_delta = 0.0
        tested_short_symbol: str | None = None
        short_touch = False
        earliest_exp: date | None = None
        underlying = "NIFTY"
        legs_meta: list[dict[str, Any]] = []

        for lg in legs:
            try:
                inst = await mkt.get_instrument(db, lg.trading_symbol)
            except Exception as exc:
                get_logger(__name__).debug("adjustment_instrument_lookup_skipped", error=str(exc))
                continue
            underlying = inst.underlying_name
            legs_meta.append(
                {
                    "side": str(lg.side).upper(),
                    "option_type": inst.option_type,
                    "strike_price": inst.strike_price,
                    "expiry_date": inst.expiry_date,
                    "quantity": lg.quantity,
                    "entry_price": lg.average_entry_price,
                    "current_price": lg.current_price,
                }
            )
            if str(lg.side).upper() != "SELL":
                continue
            if inst.expiry_date and (earliest_exp is None or inst.expiry_date < earliest_exp):
                earliest_exp = inst.expiry_date
            if underlying not in spot_cache:
                try:
                    s_inst = await mkt.get_instrument(db, underlying)
                    s_q = await broker.get_quote(s_inst.exchange, s_inst.token, s_inst.trading_symbol)
                    spot_cache[underlying] = s_q.ltp
                except Exception:
                    spot_cache[underlying] = inst.strike_price or Decimal("24500.00")
            spot_px = spot_cache[underlying]
            if inst.strike_price is not None and inst.option_type in {"CE", "PE"}:
                if inst.option_type == "CE" and spot_px >= inst.strike_price:
                    short_touch = True
                    tested_short_symbol = lg.trading_symbol
                elif inst.option_type == "PE" and spot_px <= inst.strike_price:
                    short_touch = True
                    tested_short_symbol = lg.trading_symbol
                g = compute_option_greeks(
                    spot_price=spot_px,
                    strike_price=inst.strike_price,
                    expiry_date=inst.expiry_date or (today_ist + timedelta(days=3)),
                    option_type=inst.option_type,
                    market_price=Decimal(str(lg.current_price)),
                    as_of_utc=to_utc(now),
                )
                abs_d = abs(float(g.delta))
                if abs_d > max_short_delta:
                    max_short_delta = abs_d
                    if tested_short_symbol is None:
                        tested_short_symbol = lg.trading_symbol

        strat_code = str(getattr(legs[0], "strategy_code", None) or "IRON_CONDOR")
        reason = evaluate_premium_exit_discipline(
            strategy_code=strat_code,
            legs_meta=legs_meta,
            spot_price=spot_cache.get(underlying),
            net_pnl_inr=net_mtm,
            now_ist=now_ist,
            is_short_vol_override=True,
        )
        recommended_rule: str | None = None
        if reason == "2X_CREDIT_LOSS_EXIT":
            recommended_rule = "TWO_X_CREDIT_LOSS"
        elif (
            reason in {"SHORT_STRIKE_TOUCH_EXIT", "SHORT_LEG_DELTA_BREACH_EXIT"}
            or short_touch
            or max_short_delta >= 0.30
        ):
            recommended_rule = "ROLL_TESTED_SIDE"
        elif max_short_delta >= 0.28:
            recommended_rule = "DELTA_BREACH_HEDGE"

        if recommended_rule is not None:
            out.append(
                {
                    "basket_id": b_id,
                    "execution_mode": mode_key,
                    "underlying_name": underlying,
                    "strategy_code": str(getattr(legs[0], "strategy_code", None) or "IRON_CONDOR"),
                    "tested_short_symbol": tested_short_symbol or short_legs[0].trading_symbol,
                    "net_entry_credit_inr": str(entry_credit.quantize(Decimal("0.01"))),
                    "net_mtm_inr": str(net_mtm.quantize(Decimal("0.01"))),
                    "max_short_leg_delta": round(max_short_delta, 4),
                    "short_strike_touched": short_touch,
                    "recommended_rule": recommended_rule,
                    "trigger_reason": reason or "DELTA_WARNING",
                }
            )
    return out


def _dec_str_or_none(val: Any) -> str | None:
    if val is None:
        return None
    try:
        return str(Decimal(str(val)).quantize(Decimal("0.01")))
    except Exception:
        return None


async def _count_prior_rolls(db: AsyncSession, *, user_id: uuid.UUID, basket_id: str) -> int:
    """Prior ROLL_TESTED_SIDE proposals staged for this basket (rolls already used)."""
    rows = (
        await db.scalars(
            select(TradeProposal)
            .where(TradeProposal.user_id == user_id)
            .order_by(desc(TradeProposal.created_at))
            .limit(200)
        )
    ).all()
    count = 0
    for row in rows:
        if row.status not in {"EXECUTED", "PARTIAL_ABORTED", "EXECUTING", "APPROVED"}:
            continue
        snap = row.analysis_snapshot or {}
        if str(snap.get("source_basket_id") or "") == basket_id and str(
            snap.get("adjustment_rule") or ""
        ).upper() == "ROLL_TESTED_SIDE":
            count += 1
    return count


async def _build_adjustment_facts(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    user_id: uuid.UUID,
    basket_id: str,
    rule: str,
    match: dict[str, Any],
    tested_inst: Instrument,
    roll_inst: Instrument,
    adjustment_decision: dict[str, Any] | None,
    now_utc: datetime | None,
) -> dict[str, Any]:
    """Structured condor-roll facts persisted on the proposal for approver review.

    Every field is sourced from live basket state, broker quotes, payoff math,
    or the threaded ``evaluate_condor_adjustment`` decision. Anything that
    cannot be sourced at staging time stays null — never fabricated.
    """
    now = now_utc or utc_now()
    today_ist = now.astimezone(IST).date()
    facts: dict[str, Any] = {
        "rule": rule,
        "basket_id": basket_id,
        "tested_strike": _dec_str_or_none(tested_inst.strike_price),
        "tested_option_type": tested_inst.option_type,
        "tested_trading_symbol": tested_inst.trading_symbol,
        "short_delta": None,
        "roll_credit_inr": None,
        "original_credit_inr": _dec_str_or_none(match.get("net_entry_credit_inr")),
        "max_loss_before_inr": None,
        "max_loss_after_inr": None,
        "rolls_used": await _count_prior_rolls(db, user_id=user_id, basket_id=basket_id),
        "max_rolls": 1,
        "new_strikes": [_dec_str_or_none(roll_inst.strike_price)],
        "new_trading_symbols": [roll_inst.trading_symbol],
        "trigger_reason": match.get("trigger_reason"),
    }
    if rule != "ROLL_TESTED_SIDE":
        return facts

    # Basket legs (live or paper, mirroring scan_adjustment_candidates grouping).
    settings = get_settings()
    mode_key = "LIVE" if settings.trading_mode.value.startswith("LIVE") else "PAPER"
    basket_rows: list[Any] = []
    try:
        basket_uuid = uuid.UUID(basket_id)
    except ValueError:
        basket_uuid = None
    if basket_uuid is not None:
        if mode_key == "LIVE":
            basket_rows = list(
                (
                    await db.scalars(
                        select(Position).where(
                            Position.user_id == user_id,
                            Position.basket_id == basket_uuid,
                            Position.status == "OPEN",
                        )
                    )
                ).all()
            )
        else:
            acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
            if acc is not None:
                basket_rows = list(
                    (
                        await db.scalars(
                            select(PaperPosition).where(
                                PaperPosition.paper_account_id == acc.id,
                                PaperPosition.basket_id == basket_uuid,
                                PaperPosition.status == "OPEN",
                            )
                        )
                    ).all()
                )

    mkt = MarketDataService(broker)
    legs_meta: list[dict[str, Any]] = []
    tested_pos: Any = None
    wing_strike: Decimal | None = None
    for row in basket_rows:
        try:
            inst = await mkt.get_instrument(db, row.trading_symbol)
        except Exception as exc:
            logger.debug("adjustment_facts_instrument_skipped", symbol=row.trading_symbol, error=str(exc))
            continue
        legs_meta.append(
            {
                "side": str(row.side).upper(),
                "option_type": inst.option_type,
                "strike_price": inst.strike_price,
                "quantity": int(row.quantity),
                "entry_price": Decimal(str(row.average_entry_price)),
                "current_price": Decimal(str(row.current_price)),
                "trading_symbol": row.trading_symbol,
            }
        )
        if row.trading_symbol == tested_inst.trading_symbol:
            tested_pos = row
        if str(row.side).upper() == "BUY" and inst.option_type == tested_inst.option_type:
            wing_strike = inst.strike_price
    if wing_strike is not None:
        facts["new_strikes"] = [_dec_str_or_none(roll_inst.strike_price), _dec_str_or_none(wing_strike)]

    def _payoff_max_loss(specs: list[OptionLegSpec]) -> Decimal | None:
        if not specs:
            return None
        summary = analyze_strategy_payoff(specs)
        return summary.max_loss_inr

    pre_specs = [
        OptionLegSpec(
            option_type=str(m["option_type"]),
            side=str(m["side"]),
            strike=Decimal(str(m["strike_price"])),
            premium=Decimal(str(m["entry_price"])),
            quantity=int(m["quantity"]),
        )
        for m in legs_meta
        if m.get("option_type") in {"CE", "PE"} and m.get("strike_price") is not None
    ]
    facts["max_loss_before_inr"] = _dec_str_or_none(_payoff_max_loss(pre_specs))

    # Tested short-leg delta from BSM at current spot/marks when available.
    if tested_pos is not None and tested_inst.strike_price is not None:
        try:
            spot_inst = await mkt.get_instrument(db, tested_inst.underlying_name)
            spot_q = await broker.get_quote(spot_inst.exchange, spot_inst.token, spot_inst.trading_symbol)
            if spot_q.ltp > Decimal("0"):
                greeks = compute_option_greeks(
                    spot_price=spot_q.ltp,
                    strike_price=tested_inst.strike_price,
                    expiry_date=tested_inst.expiry_date or (today_ist + timedelta(days=3)),
                    option_type=str(tested_inst.option_type),
                    market_price=Decimal(str(tested_pos.current_price)),
                    as_of_utc=to_utc(now),
                )
                facts["short_delta"] = round(abs(float(greeks.delta)), 4)
        except Exception:
            facts["short_delta"] = None
    if facts["short_delta"] is None and match.get("max_short_leg_delta") is not None:
        facts["short_delta"] = float(match["max_short_leg_delta"])

    # Roll credit + post-roll max loss from live quotes (buy back tested short
    # at ask, sell the roll strike at bid).
    if tested_pos is not None and roll_inst.strike_price is not None:
        try:
            qty = Decimal(int(tested_pos.quantity))
            tested_q = await broker.get_quote(tested_inst.exchange, tested_inst.token, tested_inst.trading_symbol)
            roll_q = await broker.get_quote(roll_inst.exchange, roll_inst.token, roll_inst.trading_symbol)
            buyback_px = tested_q.ask_price or tested_q.ltp
            roll_px = roll_q.bid_price or roll_q.ltp
            if buyback_px > Decimal("0") and roll_px > Decimal("0") and qty > Decimal("0"):
                facts["roll_credit_inr"] = _dec_str_or_none((roll_px - buyback_px) * qty)
                realized_close = (Decimal(str(tested_pos.average_entry_price)) - buyback_px) * qty
                post_specs = [
                    OptionLegSpec(
                        option_type=str(m["option_type"]),
                        side=str(m["side"]),
                        strike=(
                            roll_inst.strike_price
                            if m["trading_symbol"] == tested_inst.trading_symbol
                            else Decimal(str(m["strike_price"]))
                        ),
                        premium=(
                            roll_px
                            if m["trading_symbol"] == tested_inst.trading_symbol
                            else Decimal(str(m["entry_price"]))
                        ),
                        quantity=int(m["quantity"]),
                    )
                    for m in legs_meta
                    if m.get("option_type") in {"CE", "PE"} and m.get("strike_price") is not None
                ]
                post_max_loss = _payoff_max_loss(post_specs)
                if post_max_loss is not None:
                    facts["max_loss_after_inr"] = _dec_str_or_none(post_max_loss - realized_close)
        except Exception:
            logger.debug("adjustment_roll_quote_failed", basket_id=basket_id, exc_info=True)

    # A threaded evaluate_condor_adjustment decision is authoritative for the
    # untested-side roll math it already validated.
    if adjustment_decision:
        if adjustment_decision.get("tested_short_delta") is not None:
            facts["short_delta"] = float(Decimal(str(adjustment_decision["tested_short_delta"])))
        if adjustment_decision.get("tested_strike") is not None:
            facts["tested_strike"] = _dec_str_or_none(adjustment_decision["tested_strike"])
        if adjustment_decision.get("tested_option_type"):
            facts["tested_option_type"] = str(adjustment_decision["tested_option_type"])
        if adjustment_decision.get("roll_credit_inr") is not None:
            facts["roll_credit_inr"] = _dec_str_or_none(adjustment_decision["roll_credit_inr"])
        if adjustment_decision.get("original_credit_inr") is not None:
            facts["original_credit_inr"] = _dec_str_or_none(adjustment_decision["original_credit_inr"])
        if adjustment_decision.get("original_max_loss_inr") is not None:
            facts["max_loss_before_inr"] = _dec_str_or_none(adjustment_decision["original_max_loss_inr"])
        if adjustment_decision.get("post_roll_max_loss_inr") is not None:
            facts["max_loss_after_inr"] = _dec_str_or_none(adjustment_decision["post_roll_max_loss_inr"])
        new_strikes = adjustment_decision.get("new_strikes")
        if isinstance(new_strikes, list) and new_strikes:
            facts["new_strikes"] = [_dec_str_or_none(s) for s in new_strikes]
        if adjustment_decision.get("rolls_used") is not None:
            facts["rolls_used"] = int(adjustment_decision["rolls_used"])
    return facts


async def _load_basket_positions(
    db: AsyncSession, *, user_id: uuid.UUID, basket_id: str
) -> list[Any]:
    """Open live/paper positions for a basket (mode from settings)."""
    try:
        basket_uuid = uuid.UUID(basket_id)
    except ValueError:
        return []
    settings = get_settings()
    if settings.trading_mode.value.startswith("LIVE"):
        return list(
            (
                await db.scalars(
                    select(Position).where(
                        Position.user_id == user_id,
                        Position.basket_id == basket_uuid,
                        Position.status.in_(["OPEN", "EXIT_REJECTED"]),
                    )
                )
            ).all()
        )
    acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
    if acc is None:
        return []
    return list(
        (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.basket_id == basket_uuid,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
    )


async def stage_adjustment_proposal(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    user_id: uuid.UUID,
    basket_id: str,
    adjustment_rule: str,
    now_utc: datetime | None = None,
    adjustment_decision: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a hash-bound pre-approved adjustment proposal executed via marketable-limit baskets."""
    rule = adjustment_rule.strip().upper()
    if rule not in ADJUSTMENT_RULES_CATALOG:
        raise NotFoundError("AdjustmentRule", rule)

    settings = get_settings()
    # H-11: the enable flag binds every staging path, not just the
    # monitor auto-path.
    if settings.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
        await assert_adjustment_backtested(db, rule_code=rule)
        if not settings.condor_adjustment_enabled:
            raise SafetyViolationError(
                "Condor adjustments are disabled (CONDOR_ADJUSTMENT_ENABLED=false)",
                code="ADJUSTMENT_DISABLED",
            )

    candidates = await scan_adjustment_candidates(db, broker, user_id=user_id, now_utc=now_utc)
    match = next((c for c in candidates if c["basket_id"] == basket_id), None)
    if match is None:
        raise NotFoundError("AdjustmentBasket", basket_id)

    # H-11: roll-once is enforced here, not just recorded as a fact.
    if rule == "ROLL_TESTED_SIDE":
        prior_rolls = await _count_prior_rolls(db, user_id=user_id, basket_id=basket_id)
        if prior_rolls >= 1:
            raise SafetyViolationError(
                "Roll limit reached for this basket (max 1 roll); close the basket instead",
                code="ADJUSTMENT_ROLL_LIMIT",
            )

    # Position-sized legs (H-11): quantities derive from the actual
    # open basket, never from fresh risk sizing.
    basket_positions = await _load_basket_positions(db, user_id=user_id, basket_id=basket_id)
    if not basket_positions:
        raise NotFoundError("AdjustmentBasket", basket_id)
    mkt = MarketDataService(broker)
    tested_inst = await mkt.get_instrument(db, match["tested_short_symbol"])
    tested_pos = next((p for p in basket_positions if p.trading_symbol == tested_inst.trading_symbol), None)
    if tested_pos is None:
        raise SafetyViolationError("Tested short leg is not open in this basket", code="ADJUSTMENT_LEG_NOT_OPEN")
    position_lots = max(1, int(tested_pos.quantity) // max(1, tested_inst.lot_size))

    same_expiry_same_type = list(
        (
            await db.scalars(
                select(Instrument)
                .where(
                    Instrument.underlying_name == tested_inst.underlying_name,
                    Instrument.expiry_date == tested_inst.expiry_date,
                    Instrument.option_type == tested_inst.option_type,
                    Instrument.is_active.is_(True),
                )
                .order_by(Instrument.strike_price.asc())
            )
        ).all()
    )
    if not same_expiry_same_type:
        raise SafetyViolationError("No replacement strikes available for adjustment roll.")

    cur_idx = next(
        (i for i, row in enumerate(same_expiry_same_type) if row.trading_symbol == tested_inst.trading_symbol),
        0,
    )
    basket_strategy = str(match.get("strategy_code") or "IRON_CONDOR")
    if rule == "ROLL_TESTED_SIDE":
        new_idx = (
            min(len(same_expiry_same_type) - 1, cur_idx + 2)
            if tested_inst.option_type == "CE"
            else max(0, cur_idx - 2)
        )
        roll_inst = same_expiry_same_type[new_idx]
        if roll_inst.trading_symbol == tested_inst.trading_symbol:
            roll_inst = same_expiry_same_type[-1 if tested_inst.option_type == "CE" else 0]
        if roll_inst.trading_symbol == tested_inst.trading_symbol:
            raise SafetyViolationError(
                "No further OTM strike available in the same expiry to roll.",
                code="NO_ROLL_STRIKE_AVAILABLE",
            )
        legs_override = [
            {"trading_symbol": tested_inst.trading_symbol, "side": "BUY", "ratio": 1},
            {"trading_symbol": roll_inst.trading_symbol, "side": "SELL", "ratio": 1},
        ]
        target_strategy = basket_strategy
        primary_sym = roll_inst.trading_symbol
        primary_side = "SELL"
        replacement_inst = roll_inst
    elif rule == "TWO_X_CREDIT_LOSS":
        # Catalog action: full closing basket (H-11) — opposite side
        # for every open leg, sized from the open quantities.
        legs_override = []
        for pos_row in basket_positions:
            pos_inst = await mkt.get_instrument(db, pos_row.trading_symbol)
            lots = max(1, int(pos_row.quantity) // max(1, pos_inst.lot_size))
            legs_override.append(
                {
                    "trading_symbol": pos_row.trading_symbol,
                    "side": "BUY" if str(pos_row.side).upper() == "SELL" else "SELL",
                    "ratio": lots,
                }
            )
        # Buy-to-cover legs first so the basket never sits naked-short.
        legs_override.sort(key=lambda leg: 0 if leg["side"] == "BUY" else 1)
        target_strategy = basket_strategy
        primary_sym = str(legs_override[0]["trading_symbol"])
        primary_side = str(legs_override[0]["side"])
        replacement_inst = tested_inst
        position_lots = 1  # ratios already carry per-leg lots
    else:  # DELTA_BREACH_HEDGE: buy protective wing only (adds no short risk)
        wing_idx = (
            min(len(same_expiry_same_type) - 1, cur_idx + 1)
            if tested_inst.option_type == "CE"
            else max(0, cur_idx - 1)
        )
        wing_inst = same_expiry_same_type[wing_idx]
        if wing_inst.trading_symbol == tested_inst.trading_symbol:
            raise SafetyViolationError(
                "No protective strike available for delta hedge.",
                code="NO_HEDGE_STRIKE_AVAILABLE",
            )
        legs_override = [
            {"trading_symbol": wing_inst.trading_symbol, "side": "BUY", "ratio": 1},
        ]
        target_strategy = basket_strategy
        primary_sym = wing_inst.trading_symbol
        primary_side = "BUY"
        replacement_inst = wing_inst

    adjustment_facts = await _build_adjustment_facts(
        db,
        broker,
        user_id=user_id,
        basket_id=basket_id,
        rule=rule,
        match=match,
        tested_inst=tested_inst,
        roll_inst=replacement_inst,
        adjustment_decision=adjustment_decision,
        now_utc=now_utc,
    )

    # Post-roll max-loss guard (H-11): a roll must not increase the
    # basket's defined max loss beyond its original bound.
    if rule == "ROLL_TESTED_SIDE":
        before = adjustment_facts.get("max_loss_before_inr")
        after = adjustment_facts.get("max_loss_after_inr")
        if before is not None and after is not None and Decimal(str(after)) > Decimal(str(before)):
            raise SafetyViolationError(
                f"Roll would increase max loss from ₹{before} to ₹{after}; close the basket instead",
                code="ADJUSTMENT_MAX_LOSS_INCREASE",
            )

    svc = ProposalApprovalService(broker)
    proposal = await svc.create_proposal(
        db,
        user_id=user_id,
        trading_symbol=primary_sym,
        strategy_code=target_strategy,
        side=primary_side,
        order_type="LIMIT",
        legs_override=legs_override,
        fixed_lots=position_lots,
        analysis_snapshot={
            "strategy_code": target_strategy,
            "adjustment_rule": rule,
            "source_basket_id": basket_id,
            "adjustment_fixed_lots": position_lots,
            "trigger_reason": match["trigger_reason"],
            "adjustment": adjustment_facts,
        },
    )
    return {
        "proposal_id": str(proposal.id),
        "adjustment_rule": rule,
        "basket_id": basket_id,
        "trading_symbol": proposal.trading_symbol,
        "legs": proposal.legs_payload,
        "max_loss_inr": str(proposal.max_loss_inr),
        "status": proposal.status,
        "adjustment": adjustment_facts,
    }
