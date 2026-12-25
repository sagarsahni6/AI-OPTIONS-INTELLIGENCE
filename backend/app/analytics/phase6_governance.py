"""Phase 6 feature governance registry: profit-term hypotheses, live measurements & kill criteria."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time_utils import utc_now
from app.models.market import OptionChainSnapshot
from app.models.risk import RiskEvent
from app.models.trading import TradeJournal
from app.models.user import SystemSetting
from app.option_chain.gex_v2 import evaluate_gex_v2_outcome_validation
from app.risk.profit_gates import group_logical_journal_trades

PHASE6_FEATURE_SPECS: list[dict[str, str]] = [
    {
        "feature_key": "IVP_VRP_AUTO_GATING",
        "category": "6A_EDGE",
        "title": "IV Percentile / VRP Dashboard & Auto-Gating",
        "profit_term": "EDGE_AND_BLOW_UPS",
        "hypothesis": (
            "Selling premium only when IVP > 30 (half size) / > 60 (full size) "
            "& VRP > 0 avoids underpaid gamma risk."
        ),
        "kill_criterion": "Short-vol net expectancy < 0 over >= 30 trades when IVP > 60.",
    },
    {
        "feature_key": "SVI_VOL_SURFACE",
        "category": "6A_EDGE",
        "title": "SVI Vol Surface & Skew/Term-Structure Signals",
        "profit_term": "EDGE_AND_SIZE",
        "hypothesis": (
            "Bounded Gatheral SVI fit detects rich/cheap wings >= 1.5 vol pts "
            "& prices calendar/skew POP from surface."
        ),
        "kill_criterion": "Skew/calendar trades fail R16 >= 0.15x expectancy over >= 25 closed shadow trades.",
    },
    {
        "feature_key": "GEX_V2_PROFILE",
        "category": "6A_EDGE",
        "title": "GEX v2 Dealer Gamma, Flip Level & Validation Gate",
        "profit_term": "EDGE_AND_BLOW_UPS",
        "hypothesis": (
            "Pinning vs trend bias around interpolated gamma-flip improves "
            "0DTE wing selection once outcome-validated."
        ),
        "kill_criterion": "Post-validation GEX-aligned net expectancy <= 0 over >= 20 recorded outcomes.",
    },
    {
        "feature_key": "TUESDAY_0DTE_PLAYBOOK",
        "category": "6A_EDGE",
        "title": "Tuesday 0DTE Playbook",
        "profit_term": "FREQUENCY_AND_BLOW_UPS",
        "hypothesis": (
            "Defined-risk iron flies/condors before 13:30 IST with <=0.5% risk "
            "budget, ELM margin & 15:15 flatten harvest expiry theta."
        ),
        "kill_criterion": "0DTE net expectancy < 0 over >= 20 Tuesday expiry sessions or >0.5% budget breach.",
    },
    {
        "feature_key": "MACRO_EVENT_ENGINE",
        "category": "6A_EDGE",
        "title": "RBI/FOMC/CPI/Budget/Earnings Event Engine",
        "profit_term": "BLOW_UPS_AND_EDGE",
        "hypothesis": "Calendar-driven 2-day short-vol blackout and 0.5x event sizing prevent gap-volatility blow-ups.",
        "kill_criterion": "Unlogged event override or event-window drawdown >= 3% in a single catalyst.",
    },
    {
        "feature_key": "STOCK_FNO_SCANNER",
        "category": "6A_EDGE",
        "title": "Stock F&O Momentum Scanner (Risk-Engine Gated)",
        "profit_term": "FREQUENCY_AND_EDGE",
        "hypothesis": (
            "Single-stock momentum spread candidates diversification-screened "
            "via DeterministicRiskEngine add uncorrelated setups."
        ),
        "kill_criterion": "Stock F&O cohort trailing 30-trade expectancy < 0 or cost ratio > 25%.",
    },
    {
        "feature_key": "ADJUSTMENT_ENGINE",
        "category": "6B_EXECUTION",
        "title": "Rule-Based Adjustment Engine",
        "profit_term": "BLOW_UPS_AND_EDGE",
        "hypothesis": "Backtested roll/hedge/2x-credit exits cut tail losses before full wing max-loss.",
        "kill_criterion": "Adjusted basket worst-case drawdown exceeds unadjusted backtest baseline.",
    },
    {
        "feature_key": "ZERODHA_KITE_CROSSCHECK",
        "category": "6B_EXECUTION",
        "title": "Second Broker (Zerodha Kite) Failover & Quote Cross-Check",
        "profit_term": "BLOW_UPS_AND_SLIPPAGE",
        "hypothesis": (
            "Fail-closed dual-feed quote disagreement check prevents trading "
            "on corrupted single-broker ticks."
        ),
        "kill_criterion": "Unreconciled cross-broker divergence > 1.5% on active order entry.",
    },
    {
        "feature_key": "TRADE_MEMORY_CITATIONS",
        "category": "6C_INTELLIGENCE",
        "title": "Trade-Memory Retrieval with Mandatory Citations",
        "profit_term": "EDGE_AND_BLOW_UPS",
        "hypothesis": (
            "Citing matching historical TradeJournal + OptionChainSnapshot "
            "analogs suppresses repeat losing regimes."
        ),
        "kill_criterion": "Agents with veto precision < 45% or ungrounded external citations demoted to ADVISORY_ONLY.",
    },
    {
        "feature_key": "ADAPTIVE_REGIME_ALLOCATOR",
        "category": "6C_INTELLIGENCE",
        "title": "Trend/Range/Vol-Expansion Regime Sleeve Allocator",
        "profit_term": "EDGE_AND_SIZE",
        "hypothesis": (
            "Tilting 3-sleeve risk weights inside Phase 4 limits by macro "
            "regime requires >=4w/30-trade shadow proof."
        ),
        "kill_criterion": "Shadow allocator expectancy <= fixed baseline expectancy.",
    },
    {
        "feature_key": "RISK_COCKPIT",
        "category": "6D_CONTROL_MONEY",
        "title": "Unified Risk Cockpit",
        "profit_term": "BLOW_UPS",
        "hypothesis": (
            "Single-screen visibility into Greeks, -3%/+10pt stress, margin "
            "trajectory, drawdown & scaling stages speeds intervention."
        ),
        "kill_criterion": "Manual kill-switch or safety-review action unavailable without confirmation.",
    },
    {
        "feature_key": "MOBILE_CONFIRMED_APPROVALS",
        "category": "6D_CONTROL_MONEY",
        "title": "Mobile Confirmed Approvals & Action-Linked Alerts",
        "profit_term": "BLOW_UPS",
        "hypothesis": (
            "In-app confirmation + payoff/max-loss/net-EV mobile view prevents accidental one-tap live executions."
        ),
        "kill_criterion": "Any live approval permitted from chat without in-app confirmation.",
    },
    {
        "feature_key": "JOURNAL_TAX_RECONCILIATION",
        "category": "6D_CONTROL_MONEY",
        "title": "Journal Analytics & Broker-Reconciled Tax Pack",
        "profit_term": "COSTS_AND_SLIPPAGE",
        "hypothesis": (
            "Hour-of-day expectancy, <25% cost-ratio monitoring & Sec 43(5) "
            "fill reconciliation eliminate friction leaks."
        ),
        "kill_criterion": "Weekly total costs (charges + slippage) >= 25% of gross PnL.",
    },
    {
        "feature_key": "STRATEGY_LAB_SIMULATOR",
        "category": "6E_RESEARCH",
        "title": "Strategy Lab Payoff Builder & Send-to-Shadow",
        "profit_term": "EDGE_AND_SIZE",
        "hypothesis": (
            "Pre-staging custom multi-leg spreads with what-if Greeks before "
            "28d/42d shadow gates prevents live curve-fitting."
        ),
        "kill_criterion": "Custom strategy bypasses SHADOW promotion gate into live trading.",
    },
]


async def evaluate_phase6_governance_report(
    db: AsyncSession,
    *,
    user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Return every Phase 6 feature with its profit term, kill criterion & measured recorded evidence."""
    settings = get_settings()
    since = utc_now() - timedelta(days=90)

    chain_snaps = int(
        await db.scalar(select(func.count(OptionChainSnapshot.id)).where(OptionChainSnapshot.snapshot_ts >= since)) or 0
    )
    j_stmt = select(TradeJournal).where(
        TradeJournal.outcome_status.in_(["WIN", "LOSS", "BREAKEVEN"]),
        TradeJournal.exit_ts >= since,
    )
    if user_id is not None:
        j_stmt = j_stmt.where(TradeJournal.user_id == user_id)
    logical = group_logical_journal_trades(list((await db.scalars(j_stmt)).all()))
    total_trades = len(logical)
    total_net = round(sum((float(t["net_pnl_inr"]) for t in logical), 0.0), 2)
    total_costs = round(sum((float(t["charges_inr"] + t["slippage_inr"]) for t in logical), 0.0), 2)
    total_gross = round(sum((float(t["gross_pnl_inr"]) for t in logical), 0.0), 2)
    cost_ratio_pct = round((total_costs / max(1.0, abs(total_gross))) * 100.0, 2) if total_trades > 0 else 0.0
    zero_dte_trades = [
        t for t in logical if "0DTE" in str(t["strategy_code"]).upper() or "IRON_FLY" in str(t["strategy_code"]).upper()
    ]
    gex_val = await evaluate_gex_v2_outcome_validation(db)

    adj_bt_row = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == "adjustment_rule_backtests"))
    adj_backtests = dict((adj_bt_row.setting_value or {}) if adj_bt_row else {})
    cls_row = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == "active_regime_classifier"))
    active_cls = dict((cls_row.setting_value or {}) if cls_row else {})
    ev_logs_cnt = int(
        await db.scalar(select(func.count(RiskEvent.id)).where(RiskEvent.event_type == "EVENT_ENGINE_ACTION")) or 0
    )

    items: list[dict[str, Any]] = []
    for spec in PHASE6_FEATURE_SPECS:
        fk = spec["feature_key"]
        measured: dict[str, Any] = {"recorded_journal_trades": total_trades, "recorded_chain_snapshots": chain_snaps}
        status = "ACTIVE"
        if fk == "GEX_V2_PROFILE":
            measured = {
                "validated_samples": gex_val["validated_samples"],
                "aligned_expectancy_inr": gex_val["aligned_expectancy_inr"],
                "may_gate_trades": gex_val["may_gate_trades"],
            }
            status = str(gex_val["status"])
        elif fk == "TUESDAY_0DTE_PLAYBOOK":
            exp_0dte = (
                round(sum((float(t["net_pnl_inr"]) for t in zero_dte_trades), 0.0) / len(zero_dte_trades), 2)
                if zero_dte_trades
                else 0.0
            )
            measured = {"zero_dte_trades": len(zero_dte_trades), "expectancy_inr": exp_0dte}
            if len(zero_dte_trades) >= 20 and exp_0dte < 0.0:
                status = "KILLED"
        elif fk == "ADJUSTMENT_ENGINE":
            measured = {"backtested_rules": sorted(adj_backtests.keys()), "count": len(adj_backtests)}
            status = "ACTIVE" if adj_backtests else "BACKTEST_REQUIRED_FOR_LIVE"
        elif fk == "ZERODHA_KITE_CROSSCHECK":
            measured = {
                "primary_broker": settings.broker_adapter,
                "secondary_quote_broker": settings.secondary_quote_broker or "UNCONFIGURED",
                "max_divergence_pct": settings.quote_crosscheck_max_divergence_pct,
            }
        elif fk == "ADAPTIVE_REGIME_ALLOCATOR":
            measured = {
                "active_version": active_cls.get("active_version") or settings.regime_classifier_version,
                "shadow_proven": bool(active_cls),
            }
        elif fk == "MACRO_EVENT_ENGINE":
            measured = {"logged_event_decisions": ev_logs_cnt, "blackout_days": settings.short_vol_event_blackout_days}
        elif fk == "JOURNAL_TAX_RECONCILIATION":
            measured = {
                "trades": total_trades,
                "net_pnl_inr": total_net,
                "cost_ratio_pct": cost_ratio_pct,
                "target_pct": settings.weekly_cost_ratio_target_pct,
            }
            if total_trades >= 10 and cost_ratio_pct >= float(settings.weekly_cost_ratio_target_pct):
                status = "COST_WARNING"

        items.append({**spec, "status": status, "measured_evidence": measured})

    return {
        "phase": "PHASE_6_FEATURES",
        "feature_count": len(items),
        "features": items,
    }
