"""Phase 4 reporting: weekly expectancy/cost/adherence reports, monthly realized-equity resize & F&O tax pack."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.slippage import build_weekly_slippage_report
from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter
from app.core.config import TradingMode, get_settings
from app.core.time_utils import IST, to_ist, utc_now
from app.models.paper import PaperAccount
from app.models.risk import RiskCheck, RiskEvent, RiskProfile
from app.models.trading import BrokerOrder, Execution, TradeJournal
from app.risk.kill_switch import get_or_create_risk_profile
from app.risk.profit_gates import group_logical_journal_trades


async def generate_weekly_performance_report(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    days: int = 7,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build weekly report: expectancy by strategy/regime, slippage, cost ratio (<25%), rule adherence."""
    lookback = max(1, min(90, int(days)))
    now = now_utc or utc_now()
    since = now - timedelta(days=lookback)
    settings = get_settings()

    j_rows = list(
        (
            await db.scalars(
                select(TradeJournal)
                .where(
                    TradeJournal.user_id == user_id,
                    TradeJournal.outcome_status != "REJECTED",
                    TradeJournal.exit_ts.is_not(None),
                    TradeJournal.exit_ts >= since,
                )
                .order_by(desc(TradeJournal.exit_ts))
            )
        ).all()
    )
    logical_trades = group_logical_journal_trades(j_rows)

    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    total_net = Decimal("0.00")
    total_gross = Decimal("0.00")
    total_charges = Decimal("0.00")
    total_slippage = Decimal("0.00")

    for tr in logical_trades:
        code = tr["strategy_code"]
        reg = tr["market_regime"]
        net_v = tr["net_pnl_inr"]
        gross_v = tr["gross_pnl_inr"]
        chg_v = tr["charges_inr"]
        slp_v = tr["slippage_inr"]

        total_net += net_v
        total_gross += gross_v
        total_charges += chg_v
        total_slippage += slp_v

        b = buckets.setdefault(
            (code, reg),
            {
                "strategy_code": code,
                "market_regime": reg,
                "trades": 0,
                "wins": 0,
                "gross_profit_inr": Decimal("0.00"),
                "gross_loss_inr": Decimal("0.00"),
                "net_pnl_inr": Decimal("0.00"),
                "charges_inr": Decimal("0.00"),
                "slippage_inr": Decimal("0.00"),
            },
        )
        b["trades"] += 1
        if tr["is_win"]:
            b["wins"] += 1
            b["gross_profit_inr"] += max(Decimal("0.00"), net_v)
        elif net_v < Decimal("0.00"):
            b["gross_loss_inr"] += abs(net_v)
        b["net_pnl_inr"] += net_v
        b["charges_inr"] += chg_v
        b["slippage_inr"] += slp_v

    by_strategy_regime: list[dict[str, Any]] = []
    for (_c, _r), b in buckets.items():
        n = b["trades"]
        wr = round((b["wins"] / n) * 100.0, 2) if n > 0 else 0.0
        exp = (b["net_pnl_inr"] / Decimal(n)).quantize(Decimal("0.01")) if n > 0 else Decimal("0.00")
        pf = (
            round(float(b["gross_profit_inr"] / b["gross_loss_inr"]), 2)
            if b["gross_loss_inr"] > Decimal("0")
            else (2.0 if b["gross_profit_inr"] > Decimal("0") else 0.0)
        )
        by_strategy_regime.append(
            {
                "strategy_code": b["strategy_code"],
                "market_regime": b["market_regime"],
                "trades": n,
                "wins": b["wins"],
                "win_rate_pct": wr,
                "expectancy_inr": str(exp),
                "profit_factor": pf,
                "net_pnl_inr": str(b["net_pnl_inr"].quantize(Decimal("0.01"))),
                "charges_inr": str(b["charges_inr"].quantize(Decimal("0.01"))),
                "slippage_inr": str(b["slippage_inr"].quantize(Decimal("0.01"))),
            }
        )
    by_strategy_regime.sort(key=lambda r: float(r["net_pnl_inr"]), reverse=True)

    exec_slip = await build_weekly_slippage_report(db, user_id=user_id, days=lookback)
    total_costs = (total_charges + total_slippage).quantize(Decimal("0.01"))
    gross_base = abs(total_gross)
    cost_ratio_pct = (
        round(float(total_costs / gross_base) * 100.0, 2)
        if gross_base > Decimal("0.00")
        else (100.0 if total_costs > Decimal("0.00") else 0.0)
    )
    target_cost_pct = float(settings.weekly_cost_ratio_target_pct)

    # Rule adherence audit from RiskCheck + RiskEvent logs
    rc_rows = list(
        (
            await db.scalars(
                select(RiskCheck).where(RiskCheck.user_id == user_id, RiskCheck.checked_at >= since)
            )
        ).all()
    )
    re_rows = list(
        (
            await db.scalars(
                select(RiskEvent).where(RiskEvent.user_id == user_id, RiskEvent.occurred_at >= since)
            )
        ).all()
    )
    total_checks = len(rc_rows)
    passed_checks = sum(1 for c in rc_rows if c.passed)
    blocked_checks = total_checks - passed_checks
    adherence_pct = round((passed_checks / total_checks) * 100.0, 2) if total_checks > 0 else 100.0

    lockouts = sum(
        1 for e in re_rows if "LOCKOUT" in e.event_type or "KILL_SWITCH" in e.event_type or "STOP" in e.event_type
    )

    return {
        "window_days": lookback,
        "since_utc": since.isoformat(),
        "until_utc": now.isoformat(),
        "total_trades": len(logical_trades),
        "gross_pnl_inr": str(total_gross.quantize(Decimal("0.01"))),
        "net_pnl_inr": str(total_net.quantize(Decimal("0.01"))),
        "charges_inr": str(total_charges.quantize(Decimal("0.01"))),
        "slippage_inr": str(total_slippage.quantize(Decimal("0.01"))),
        "total_costs_inr": str(total_costs),
        "cost_ratio_pct": cost_ratio_pct,
        "cost_ratio_target_pct": target_cost_pct,
        "within_cost_target": cost_ratio_pct < target_cost_pct,
        "by_strategy_regime": by_strategy_regime,
        "execution_slippage": exec_slip,
        "rule_adherence": {
            "total_risk_checks": total_checks,
            "passed_risk_checks": passed_checks,
            "blocked_risk_checks": blocked_checks,
            "check_pass_rate_pct": adherence_pct,
            "risk_lockout_or_halt_events": lockouts,
            "adherence_status": "COMPLIANT" if lockouts == 0 else "WARNINGS_PRESENT",
        },
    }


async def compute_or_apply_monthly_equity_resize(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    broker: BrokerAdapter | None = None,
    apply_resize: bool = False,
    lookback_days: int = 30,
) -> dict[str, Any]:
    """Compute (and optionally apply) monthly position-sizing capital resize on realised equity."""
    settings = get_settings()
    profile: RiskProfile = await get_or_create_risk_profile(db, user_id)
    prev_capital = profile.capital_inr.quantize(Decimal("0.01"))
    since = utc_now() - timedelta(days=max(7, min(365, lookback_days)))

    j_rows = list(
        (
            await db.scalars(
                select(TradeJournal).where(
                    TradeJournal.user_id == user_id,
                    TradeJournal.outcome_status != "REJECTED",
                    TradeJournal.exit_ts.is_not(None),
                    TradeJournal.exit_ts >= since,
                )
            )
        ).all()
    )
    realized_period_pnl = sum((r.net_pnl_inr for r in j_rows), Decimal("0.00")).quantize(Decimal("0.01"))

    if settings.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED and broker is not None:
        try:
            funds = await broker.get_funds()
            realized_equity = max(
                Decimal("1000.00"),
                (funds.net_available_inr + funds.utilized_margin_inr).quantize(Decimal("0.01")),
            )
            equity_source = "LIVE_BROKER_EQUITY"
        except Exception:
            realized_equity = max(Decimal("1000.00"), (prev_capital + realized_period_pnl).quantize(Decimal("0.01")))
            equity_source = "JOURNAL_REALIZED_FALLBACK"
    else:
        paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
        if paper_acc is not None and paper_acc.cash_balance_inr != paper_acc.initial_capital_inr:
            realized_equity = max(Decimal("1000.00"), paper_acc.cash_balance_inr.quantize(Decimal("0.01")))
            equity_source = "PAPER_ACCOUNT_CASH_EQUITY"
        else:
            realized_equity = max(Decimal("1000.00"), (prev_capital + realized_period_pnl).quantize(Decimal("0.01")))
            equity_source = "JOURNAL_REALIZED_EQUITY"

    prem_budget = (realized_equity * settings.premium_risk_per_trade_pct / Decimal("100")).quantize(Decimal("0.01"))
    debit_budget = (realized_equity * settings.debit_risk_per_trade_pct / Decimal("100")).quantize(Decimal("0.01"))
    zero_dte_budget = (realized_equity * settings.zero_dte_risk_budget_pct / Decimal("100")).quantize(Decimal("0.01"))

    applied = False
    if apply_resize:
        profile.capital_inr = realized_equity
        if realized_equity > profile.peak_equity_inr:
            profile.peak_equity_inr = realized_equity
        if settings.trading_mode != TradingMode.LIVE_APPROVAL_REQUIRED:
            paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
            if paper_acc is not None:
                paper_acc.initial_capital_inr = realized_equity
        db.add(
            RiskEvent(
                user_id=user_id,
                event_type="MONTHLY_REALIZED_EQUITY_RESIZE",
                severity="INFO",
                message=f"Resized capital base from ₹{prev_capital} to ₹{realized_equity} ({equity_source})",
                metadata_payload={
                    "previous_capital_inr": str(prev_capital),
                    "new_capital_inr": str(realized_equity),
                    "period_realized_pnl_inr": str(realized_period_pnl),
                    "source": equity_source,
                },
                occurred_at=utc_now(),
            )
        )
        await record_audit_log(
            db,
            action="MONTHLY_REALIZED_EQUITY_RESIZE",
            resource_type="risk_profile",
            actor_user_id=user_id,
            resource_id=str(profile.id),
            details={"previous_capital_inr": str(prev_capital), "new_capital_inr": str(realized_equity)},
        )
        await db.commit()
        applied = True

    return {
        "applied": applied,
        "lookback_days": lookback_days,
        "equity_source": equity_source,
        "previous_capital_inr": str(prev_capital),
        "period_realized_pnl_inr": str(realized_period_pnl),
        "realized_equity_inr": str(realized_equity),
        "delta_inr": str((realized_equity - prev_capital).quantize(Decimal("0.01"))),
        "resized_per_trade_budgets_inr": {
            "premium_0_5pct_inr": str(prem_budget),
            "debit_1_0pct_inr": str(debit_budget),
            "zero_dte_0_5pct_inr": str(zero_dte_budget),
        },
    }


def _parse_indian_fy_range(financial_year: str) -> tuple[datetime, datetime, str]:
    """Resolve Indian FY string like '2026-27' into inclusive IST->UTC timestamps."""
    cleaned = financial_year.strip()
    start_year = int(cleaned.split("-")[0])
    fy_label = f"{start_year}-{str(start_year + 1)[-2:]}"
    start_ist = datetime.combine(date(start_year, 4, 1), time(0, 0, 0), tzinfo=IST)
    end_ist = datetime.combine(date(start_year + 1, 3, 31), time(23, 59, 59), tzinfo=IST)
    return start_ist.astimezone(utc_now().tzinfo), end_ist.astimezone(utc_now().tzinfo), fy_label


async def generate_indian_fno_tax_export(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    financial_year: str = "2026-27",
    execution_mode: str | None = None,
    reconcile_broker: bool = True,
) -> dict[str, Any]:
    """Build India Income-Tax Sec 43(5) non-speculative F&O business P&L export & ICAI turnover."""
    start_utc, end_utc, fy_label = _parse_indian_fy_range(financial_year)
    stmt = (
        select(TradeJournal)
        .where(
            TradeJournal.user_id == user_id,
            TradeJournal.outcome_status != "REJECTED",
            TradeJournal.exit_ts.is_not(None),
            TradeJournal.exit_ts >= start_utc,
            TradeJournal.exit_ts <= end_utc,
        )
        .order_by(TradeJournal.exit_ts.asc())
    )
    if execution_mode:
        stmt = stmt.where(TradeJournal.execution_mode == execution_mode.strip().upper())
    rows = list((await db.scalars(stmt)).all())

    logical = group_logical_journal_trades(rows)
    icai_turnover = Decimal("0.00")
    gross_profit = Decimal("0.00")
    gross_loss = Decimal("0.00")
    total_gross = Decimal("0.00")
    total_charges = Decimal("0.00")
    total_slippage = Decimal("0.00")
    total_net = Decimal("0.00")

    entries: list[dict[str, Any]] = []
    for idx, tr in enumerate(logical, start=1):
        gross_v = tr["gross_pnl_inr"]
        chg_v = tr["charges_inr"]
        slp_v = tr["slippage_inr"]
        net_v = tr["net_pnl_inr"]
        turnover_contrib = abs(gross_v)

        icai_turnover += turnover_contrib
        total_gross += gross_v
        total_charges += chg_v
        total_slippage += slp_v
        total_net += net_v
        if net_v >= Decimal("0.00"):
            gross_profit += net_v
        else:
            gross_loss += abs(net_v)

        head = tr["legs"][0]
        entries.append(
            {
                "row_num": idx,
                "execution_mode": tr["execution_mode"],
                "underlying_name": tr["underlying_name"],
                "trading_symbol": head.trading_symbol,
                "strategy_code": tr["strategy_code"],
                "entry_ts_ist": to_ist(tr["entry_ts"]).isoformat() if tr["entry_ts"] else None,
                "exit_ts_ist": to_ist(tr["exit_ts"]).isoformat() if tr["exit_ts"] else None,
                "gross_pnl_inr": str(gross_v),
                "charges_inr": str(chg_v),
                "slippage_inr": str(slp_v),
                "net_pnl_inr": str(net_v),
                "icai_turnover_contribution_inr": str(turnover_contrib.quantize(Decimal("0.01"))),
            }
        )

    broker_reconciliation: dict[str, Any] | None = None
    if reconcile_broker:
        exec_rows = list(
            (
                await db.scalars(
                    select(Execution)
                    .join(BrokerOrder, Execution.broker_order_id_fk == BrokerOrder.id)
                    .where(
                        BrokerOrder.user_id == user_id,
                        Execution.executed_at >= start_utc,
                        Execution.executed_at <= end_utc,
                    )
                )
            ).all()
        )
        exec_charges = sum((e.charges_inr for e in exec_rows), Decimal("0.00")).quantize(Decimal("0.01"))
        live_logical = [tr for tr in logical if tr["execution_mode"] == "LIVE"]
        journal_live_charges = sum((tr["charges_inr"] for tr in live_logical), Decimal("0.00")).quantize(
            Decimal("0.01")
        )
        charges_delta = (journal_live_charges - exec_charges).quantize(Decimal("0.01"))
        exec_count = len(exec_rows)
        journal_live_trades = len(live_logical)
        mode_filter = execution_mode.strip().upper() if execution_mode else "ALL"
        if mode_filter == "PAPER":
            reconciled = exec_count == 0
            rec_status = "PAPER_MODE_NO_BROKER_FILLS" if reconciled else "UNEXPECTED_LIVE_FILLS"
        elif exec_count == 0 and journal_live_trades == 0:
            reconciled = True
            rec_status = "NO_LIVE_EXECUTIONS"
        else:
            reconciled = (abs(charges_delta) <= Decimal("50.00")) and (
                (exec_count > 0) == (journal_live_trades > 0)
            )
            rec_status = "MATCHED" if reconciled else "MISMATCH_REVIEW_REQUIRED"
        broker_reconciliation = {
            "status": rec_status,
            "reconciled": reconciled,
            "broker_executions_count": exec_count,
            "journal_live_trades": journal_live_trades,
            "broker_execution_charges_inr": str(exec_charges),
            "journal_live_charges_inr": str(journal_live_charges),
            "charges_delta_inr": str(charges_delta),
        }

    return {
        "financial_year": fy_label,
        "tax_classification": "NON_SPECULATIVE_BUSINESS_INCOME_SEC_43_5",
        "turnover_method": "ICAI_GUIDANCE_NOTE_SUM_ABS_PNL",
        "execution_mode_filter": execution_mode.strip().upper() if execution_mode else "ALL",
        "total_trades": len(entries),
        "icai_fno_turnover_inr": str(icai_turnover.quantize(Decimal("0.01"))),
        "gross_profit_inr": str(gross_profit.quantize(Decimal("0.01"))),
        "gross_loss_inr": str(gross_loss.quantize(Decimal("0.01"))),
        "gross_pnl_inr": str(total_gross.quantize(Decimal("0.01"))),
        "total_charges_inr": str(total_charges.quantize(Decimal("0.01"))),
        "total_slippage_inr": str(total_slippage.quantize(Decimal("0.01"))),
        "net_non_speculative_business_income_inr": str(total_net.quantize(Decimal("0.01"))),
        "broker_reconciliation": broker_reconciliation,
        "entries": entries,
    }


async def generate_journal_analytics_with_hours(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    days: int = 90,
    execution_mode: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compute expectancy by strategy, regime, and IST hour-of-day plus <25% cost-ratio tracking."""
    lookback = max(7, min(365, int(days)))
    now = now_utc or utc_now()
    since = now - timedelta(days=lookback)
    settings = get_settings()

    stmt = (
        select(TradeJournal)
        .where(
            TradeJournal.user_id == user_id,
            TradeJournal.outcome_status != "REJECTED",
            TradeJournal.exit_ts.is_not(None),
            TradeJournal.exit_ts >= since,
        )
        .order_by(desc(TradeJournal.exit_ts))
    )
    if execution_mode:
        stmt = stmt.where(TradeJournal.execution_mode == execution_mode.strip().upper())
    rows = list((await db.scalars(stmt)).all())
    logical = group_logical_journal_trades(rows)

    strat_map: dict[str, dict[str, Any]] = {}
    regime_map: dict[str, dict[str, Any]] = {}
    hour_map: dict[int, dict[str, Any]] = {}

    total_gross = Decimal("0.00")
    total_net = Decimal("0.00")
    total_charges = Decimal("0.00")
    total_slippage = Decimal("0.00")
    total_wins = 0

    def _acc(bucket: dict[str, Any], tr: dict[str, Any]) -> None:
        bucket["trades"] += 1
        if tr["is_win"]:
            bucket["wins"] += 1
        bucket["gross_pnl_inr"] += tr["gross_pnl_inr"]
        bucket["net_pnl_inr"] += tr["net_pnl_inr"]
        bucket["charges_inr"] += tr["charges_inr"]
        bucket["slippage_inr"] += tr["slippage_inr"]

    for tr in logical:
        total_gross += tr["gross_pnl_inr"]
        total_net += tr["net_pnl_inr"]
        total_charges += tr["charges_inr"]
        total_slippage += tr["slippage_inr"]
        if tr["is_win"]:
            total_wins += 1

        s_code = tr["strategy_code"]
        r_label = tr["market_regime"]
        ts_ref = tr.get("entry_ts") or tr.get("exit_ts")
        ist_hour = to_ist(ts_ref).hour if ts_ref else 9

        _acc(
            strat_map.setdefault(
                s_code,
                {
                    "strategy_code": s_code,
                    "trades": 0,
                    "wins": 0,
                    "gross_pnl_inr": Decimal("0.00"),
                    "net_pnl_inr": Decimal("0.00"),
                    "charges_inr": Decimal("0.00"),
                    "slippage_inr": Decimal("0.00"),
                },
            ),
            tr,
        )
        _acc(
            regime_map.setdefault(
                r_label,
                {
                    "market_regime": r_label,
                    "trades": 0,
                    "wins": 0,
                    "gross_pnl_inr": Decimal("0.00"),
                    "net_pnl_inr": Decimal("0.00"),
                    "charges_inr": Decimal("0.00"),
                    "slippage_inr": Decimal("0.00"),
                },
            ),
            tr,
        )
        _acc(
            hour_map.setdefault(
                ist_hour,
                {
                    "ist_hour": ist_hour,
                    "window_label": f"{ist_hour:02d}:00-{ist_hour + 1:02d}:00 IST",
                    "trades": 0,
                    "wins": 0,
                    "gross_pnl_inr": Decimal("0.00"),
                    "net_pnl_inr": Decimal("0.00"),
                    "charges_inr": Decimal("0.00"),
                    "slippage_inr": Decimal("0.00"),
                },
            ),
            tr,
        )

    def _finalize(rows_in: list[dict[str, Any]], key_fields: tuple[str, ...]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for b in rows_in:
            n = b["trades"]
            exp = (b["net_pnl_inr"] / Decimal(n)).quantize(Decimal("0.01")) if n > 0 else Decimal("0.00")
            wr = round((b["wins"] / n) * 100.0, 2) if n > 0 else 0.0
            costs = b["charges_inr"] + b["slippage_inr"]
            gbase = abs(b["gross_pnl_inr"])
            c_ratio = round(float(costs / gbase) * 100.0, 2) if gbase > Decimal("0.00") else 0.0
            row = {k: b[k] for k in key_fields}
            row.update(
                {
                    "trades": n,
                    "wins": b["wins"],
                    "win_rate_pct": wr,
                    "expectancy_inr": str(exp),
                    "gross_pnl_inr": str(b["gross_pnl_inr"].quantize(Decimal("0.01"))),
                    "net_pnl_inr": str(b["net_pnl_inr"].quantize(Decimal("0.01"))),
                    "charges_inr": str(b["charges_inr"].quantize(Decimal("0.01"))),
                    "cost_ratio_pct": c_ratio,
                }
            )
            out.append(row)
        return out

    n_total = len(logical)
    total_costs = (total_charges + total_slippage).quantize(Decimal("0.01"))
    gross_base = abs(total_gross)
    cost_ratio_pct = (
        round(float(total_costs / gross_base) * 100.0, 2)
        if gross_base > Decimal("0.00")
        else (100.0 if total_costs > Decimal("0.00") else 0.0)
    )
    target_cost_pct = float(settings.weekly_cost_ratio_target_pct)
    overall_exp = (total_net / Decimal(n_total)).quantize(Decimal("0.01")) if n_total > 0 else Decimal("0.00")

    by_strategy = sorted(
        _finalize(list(strat_map.values()), ("strategy_code",)),
        key=lambda r: float(r["net_pnl_inr"]),
        reverse=True,
    )
    by_regime = sorted(
        _finalize(list(regime_map.values()), ("market_regime",)),
        key=lambda r: float(r["net_pnl_inr"]),
        reverse=True,
    )
    by_ist_hour = sorted(
        _finalize(list(hour_map.values()), ("ist_hour", "window_label")),
        key=lambda r: int(r["ist_hour"]),
    )

    return {
        "window_days": lookback,
        "execution_mode_filter": execution_mode.strip().upper() if execution_mode else "ALL",
        "total_trades": n_total,
        "win_rate_pct": round((total_wins / n_total) * 100.0, 2) if n_total > 0 else 0.0,
        "expectancy_inr": str(overall_exp),
        "gross_pnl_inr": str(total_gross.quantize(Decimal("0.01"))),
        "net_pnl_inr": str(total_net.quantize(Decimal("0.01"))),
        "charges_inr": str(total_charges.quantize(Decimal("0.01"))),
        "slippage_inr": str(total_slippage.quantize(Decimal("0.01"))),
        "total_costs_inr": str(total_costs),
        "cost_ratio_pct": cost_ratio_pct,
        "cost_ratio_target_pct": target_cost_pct,
        "within_cost_target": cost_ratio_pct < target_cost_pct,
        "by_strategy": by_strategy,
        "by_regime": by_regime,
        "by_ist_hour": by_ist_hour,
    }


def format_fno_tax_export_csv(report: dict[str, Any]) -> str:
    """Serialize tax-ready F&O P&L pack as downloadable CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Financial Year",
            "Classification",
            "Turnover Method",
            "ICAI Turnover (INR)",
            "Gross PnL (INR)",
            "Charges (INR)",
            "Slippage (INR)",
            "Net Non-Speculative Business Income (INR)",
        ]
    )
    writer.writerow(
        [
            report["financial_year"],
            report["tax_classification"],
            report["turnover_method"],
            report["icai_fno_turnover_inr"],
            report["gross_pnl_inr"],
            report["total_charges_inr"],
            report["total_slippage_inr"],
            report["net_non_speculative_business_income_inr"],
        ]
    )
    writer.writerow([])
    writer.writerow(
        [
            "Row",
            "Mode",
            "Underlying",
            "Symbol",
            "Strategy",
            "Entry IST",
            "Exit IST",
            "Gross PnL (INR)",
            "Charges (INR)",
            "Slippage (INR)",
            "Net PnL (INR)",
            "ICAI Turnover (INR)",
        ]
    )
    for row in report["entries"]:
        writer.writerow(
            [
                row["row_num"],
                row["execution_mode"],
                row["underlying_name"],
                row["trading_symbol"],
                row["strategy_code"],
                row["entry_ts_ist"] or "",
                row["exit_ts_ist"] or "",
                row["gross_pnl_inr"],
                row["charges_inr"],
                row["slippage_inr"],
                row["net_pnl_inr"],
                row["icai_turnover_contribution_inr"],
            ]
        )
    return buf.getvalue()
