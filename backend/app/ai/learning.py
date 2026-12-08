from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utc_now
from app.models.ai import AIAgentOutput, AIAnalysis
from app.models.trading import TradeJournal


async def compute_learning_scoreboard(
    db: AsyncSession,
    *,
    lookback_days: int = 45,
) -> dict[str, Any]:
    """Build closed-loop attribution across resolved trades & AI agent directional calls."""
    cutoff = utc_now() - timedelta(days=max(1, lookback_days))
    journals = list(
        (
            await db.scalars(
                select(TradeJournal)
                .where(TradeJournal.exit_ts >= cutoff)
                .order_by(desc(TradeJournal.exit_ts))
                .limit(500)
            )
        ).all()
    )

    by_strat: dict[str, dict[str, Any]] = {}
    by_pair: dict[tuple[str, str], dict[str, Any]] = {}

    for j in journals:
        code = (j.strategy_code or "UNKNOWN").upper()
        reg = (j.market_regime or "UNKNOWN").upper()
        pnl = float(j.net_pnl_inr)
        hold_m = (
            max(0.0, (j.exit_ts - j.entry_ts).total_seconds() / 60.0)
            if (j.exit_ts is not None and j.entry_ts is not None)
            else 0.0
        )
        is_win = j.outcome_status == "WIN" or pnl > 0

        for key, store in ((code, by_strat), ((code, reg), by_pair)):
            bucket = store.setdefault(
                key,  # type: ignore[arg-type]
                {
                    "trades": 0,
                    "wins": 0,
                    "losses": 0,
                    "gross_profit": 0.0,
                    "gross_loss": 0.0,
                    "net_pnl": 0.0,
                    "hold_mins_sum": 0.0,
                },
            )
            bucket["trades"] += 1
            if is_win:
                bucket["wins"] += 1
                bucket["gross_profit"] += max(0.0, pnl)
            elif pnl < 0:
                bucket["losses"] += 1
                bucket["gross_loss"] += abs(pnl)
            bucket["net_pnl"] += pnl
            bucket["hold_mins_sum"] += hold_m

    strategy_rows: list[dict[str, Any]] = []
    calibration_by_strategy: dict[str, float] = {}
    for code, b in by_strat.items():
        n = b["trades"]
        wr = round((b["wins"] / n) * 100.0, 1) if n > 0 else 0.0
        pf = (
            round(b["gross_profit"] / b["gross_loss"], 2)
            if b["gross_loss"] > 0
            else (2.0 if b["gross_profit"] > 0 else 0.0)
        )
        exp = round(b["net_pnl"] / n, 2) if n > 0 else 0.0
        avg_hold = round(b["hold_mins_sum"] / n, 1) if n > 0 else 0.0

        cal_pts = 0.0
        if n >= 8:
            if pf >= 1.5 and wr >= 55.0:
                cal_pts = min(5.0, round((pf - 1.2) * 4.0, 2))
            elif pf < 0.85 or wr < 35.0:
                cal_pts = max(-5.0, round((pf - 1.0) * 6.0, 2))
        calibration_by_strategy[code] = cal_pts
        strategy_rows.append(
            {
                "strategy_code": code,
                "trades": n,
                "wins": b["wins"],
                "losses": b["losses"],
                "win_rate_pct": wr,
                "profit_factor": pf,
                "expectancy_inr": str(Decimal(f"{exp:.2f}")),
                "net_pnl_inr": str(Decimal(f"{b['net_pnl']:.2f}")),
                "avg_hold_minutes": avg_hold,
                "calibration_pts": cal_pts,
            }
        )
    strategy_rows.sort(key=lambda r: float(r["net_pnl_inr"]), reverse=True)

    pair_rows = []
    quarantined_pairs: list[dict[str, Any]] = []
    for (code, reg), b in by_pair.items():
        n = b["trades"]
        wr = round((b["wins"] / n) * 100.0, 1) if n > 0 else 0.0
        pf = (
            round(b["gross_profit"] / b["gross_loss"], 2)
            if b["gross_loss"] > 0
            else (2.0 if b["gross_profit"] > 0 else 0.0)
        )
        is_quarantined = n >= 10 and (pf < 0.85 or b["net_pnl"] < 0)
        row_obj = {
            "strategy_code": code,
            "market_regime": reg,
            "trades": n,
            "win_rate_pct": wr,
            "profit_factor": pf,
            "net_pnl_inr": str(Decimal(f"{b['net_pnl']:.2f}")),
            "quarantined": is_quarantined,
        }
        pair_rows.append(row_obj)
        if is_quarantined:
            quarantined_pairs.append(row_obj)
    pair_rows.sort(key=lambda r: (r["trades"], float(r["net_pnl_inr"])), reverse=True)

    # Evaluate agent directional alignment causally (post-analysis entries only, excluding degraded placeholders)
    analyses = list(
        (await db.scalars(select(AIAnalysis).where(AIAnalysis.created_at >= cutoff).limit(200))).all()
    )
    run_ids = [a.run_id for a in analyses]
    agent_outs = (
        list(
            (
                await db.scalars(
                    select(AIAgentOutput).where(
                        AIAgentOutput.run_id.in_(run_ids),
                        AIAgentOutput.status != "DEGRADED",
                    )
                )
            ).all()
        )
        if run_ids
        else []
    )
    journal_by_sym_day: dict[str, list[TradeJournal]] = {}
    for j in journals:
        journal_by_sym_day.setdefault(j.underlying_name.upper(), []).append(j)

    def _infer_journal_direction(j: TradeJournal) -> str | None:
        snap = j.decision_snapshot or {}
        d_snap = str(snap.get("direction") or "").upper()
        if d_snap in {"BULLISH", "BEARISH"}:
            return d_snap
        sym_u = j.trading_symbol.upper()
        code_u = (j.strategy_code or "").upper()
        if "BULL" in code_u or "CALL" in code_u:
            return "BULLISH"
        if "BEAR" in code_u or "PUT" in code_u:
            return "BEARISH"
        if sym_u.endswith("CE"):
            return "BULLISH"
        if sym_u.endswith("PE"):
            return "BEARISH"
        return None

    analysis_by_run = {a.run_id: a for a in analyses}
    agent_stats: dict[str, dict[str, int]] = {}
    for ao in agent_outs:
        if ao.validation_status in {"DEGRADED_WAIT", "UNCONFIGURED_PLACEHOLDER"}:
            continue
        an = analysis_by_run.get(ao.run_id)
        if an is None:
            continue
        payload = ao.output_payload or {}
        bias = str(payload.get("bias") or "NEUTRAL").upper()
        if bias not in {"BULLISH", "BEARISH"}:
            continue
        matched_j = next(
            (
                j
                for j in journal_by_sym_day.get(an.instrument.upper(), [])
                if j.entry_ts is not None
                and 0.0 <= (j.entry_ts - an.created_at).total_seconds() <= 3600.0
            ),
            None,
        )
        if matched_j is None:
            continue
        trade_dir = _infer_journal_direction(matched_j)
        if trade_dir not in {"BULLISH", "BEARISH"}:
            continue
        pnl_val = float(matched_j.net_pnl_inr)
        if pnl_val == 0.0:
            continue
        is_hit = (bias == trade_dir and pnl_val > 0.0) or (bias != trade_dir and pnl_val < 0.0)
        bucket = agent_stats.setdefault(ao.agent_key, {"calls": 0, "hits": 0})
        bucket["calls"] += 1
        if is_hit:
            bucket["hits"] += 1

    agent_rows: list[dict[str, Any]] = []
    adaptive_agent_weights: dict[str, float] = {}
    for agent_key, st in sorted(agent_stats.items()):
        calls = st["calls"]
        hit_rate = round((st["hits"] / calls) * 100.0, 1) if calls > 0 else 50.0
        mult = 1.0
        if calls >= 15:
            mult = round(max(0.60, min(1.40, 1.0 + ((hit_rate - 50.0) / 100.0))), 2)
        adaptive_agent_weights[agent_key] = mult
        agent_rows.append(
            {
                "agent_key": agent_key,
                "directional_calls": calls,
                "winning_calls": st["hits"],
                "hit_rate_pct": hit_rate,
                "adaptive_weight_multiplier": mult,
            }
        )

    return {
        "lookback_days": lookback_days,
        "sample_trades": len(journals),
        "adaptive_ready": len(journals) >= 8,
        "strategies": strategy_rows,
        "by_strategy_regime": pair_rows[:25],
        "quarantined_pairs": quarantined_pairs,
        "agents": agent_rows,
        "calibration_by_strategy": calibration_by_strategy,
        "adaptive_agent_weights": adaptive_agent_weights,
    }
