from __future__ import annotations

import math
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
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

    # Aggregate multi-leg basket journal rows into single logical trades
    grouped_trades: dict[str, list[TradeJournal]] = {}
    for j in journals:
        snap = j.decision_snapshot or {}
        b_key = str(snap.get("basket_id") or "").strip()
        if b_key:
            group_id = f"basket:{b_key}"
        elif j.entry_ts is not None and any(
            tag in (j.strategy_code or "").upper()
            for tag in ("SPREAD", "CONDOR", "BUTTERFLY", "STRANGLE", "STRADDLE", "IRON_FLY", "DECAY")
        ):
            # Legacy multi-leg rows without basket_id share (user, underlying, strategy, 5s entry bucket)
            bucket_ts = int(j.entry_ts.timestamp() // 5)
            group_id = f"legacy:{j.user_id}:{j.underlying_name}:{(j.strategy_code or '').upper()}:{bucket_ts}"
        else:
            group_id = f"single:{j.id}"
        grouped_trades.setdefault(group_id, []).append(j)

    logical_trades: list[dict[str, Any]] = []
    for _gid, legs in grouped_trades.items():
        head = legs[0]
        code = (head.strategy_code or "UNKNOWN").upper()
        reg = (head.market_regime or "UNKNOWN").upper()
        pnl = sum(float(row.net_pnl_inr) for row in legs)
        entry_candidates = [row.entry_ts for row in legs if row.entry_ts is not None]
        exit_candidates = [row.exit_ts for row in legs if row.exit_ts is not None]
        entry_ts = min(entry_candidates) if entry_candidates else None
        exit_ts = max(exit_candidates) if exit_candidates else None
        hold_m = (
            max(0.0, (exit_ts - entry_ts).total_seconds() / 60.0)
            if (exit_ts is not None and entry_ts is not None)
            else 0.0
        )
        is_win = pnl > 0 or (pnl == 0 and head.outcome_status == "WIN")
        logical_trades.append(
            {
                "underlying": head.underlying_name.upper(),
                "strategy_code": code,
                "market_regime": reg,
                "net_pnl": pnl,
                "hold_m": hold_m,
                "is_win": is_win,
                "entry_ts": entry_ts,
                "legs": legs,
            }
        )

    for tr in logical_trades:
        code = tr["strategy_code"]
        reg = tr["market_regime"]
        pnl = tr["net_pnl"]
        hold_m = tr["hold_m"]
        is_win = tr["is_win"]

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

        # Empirical-Bayes Beta-Binomial shrinkage (alpha_0=4, beta_0=4 prior)
        post_wr = (b["wins"] + 4.0) / (n + 8.0)
        post_std = math.sqrt((post_wr * (1.0 - post_wr)) / (n + 9.0))
        lcb_wr = max(0.0, post_wr - 1.28 * post_std)

        cal_pts = 0.0
        if n >= 4:
            if pf >= 1.45 and lcb_wr >= 0.45:
                cal_pts = min(6.0, round((pf - 1.15) * 4.5, 2))
            elif pf < 0.85 or (n >= 8 and wr < 35.0):
                cal_pts = max(-7.0, round((pf - 1.0) * 7.0, 2))
        calibration_by_strategy[code] = cal_pts
        strategy_rows.append(
            {
                "strategy_code": code,
                "trades": n,
                "wins": b["wins"],
                "losses": b["losses"],
                "win_rate_pct": wr,
                "posterior_win_rate_pct": round(post_wr * 100.0, 1),
                "bayesian_lcb_win_rate_pct": round(lcb_wr * 100.0, 1),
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
        is_quarantined = (n >= 10 and (pf < 0.85 or b["net_pnl"] < 0)) or (
            n >= 5 and pf < 0.65 and b["net_pnl"] < -1000.0
        )
        post_pair_wr = round(((b["wins"] + 4.0) / (n + 8.0)) * 100.0, 1)
        row_obj = {
            "strategy_code": code,
            "market_regime": reg,
            "trades": n,
            "win_rate_pct": wr,
            "posterior_win_rate_pct": post_pair_wr,
            "profit_factor": pf,
            "net_pnl_inr": str(Decimal(f"{b['net_pnl']:.2f}")),
            "quarantined": is_quarantined,
        }
        pair_rows.append(row_obj)
        if is_quarantined:
            quarantined_pairs.append(row_obj)
    pair_rows.sort(key=lambda r: (r["trades"], float(r["net_pnl_inr"])), reverse=True)

    # Evaluate agent directional alignment + veto precision causally across logical trades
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
    trades_by_sym: dict[str, list[dict[str, Any]]] = {}
    for tr in logical_trades:
        trades_by_sym.setdefault(tr["underlying"], []).append(tr)

    def _infer_trade_direction(tr: dict[str, Any]) -> str:
        legs: list[TradeJournal] = tr["legs"]
        head = legs[0]
        snap = head.decision_snapshot or {}
        d_snap = str(snap.get("direction") or "").upper()
        if d_snap in {"BULLISH", "BEARISH", "NEUTRAL"}:
            return d_snap
        code_u = tr["strategy_code"]
        if any(tag in code_u for tag in ("CONDOR", "BUTTERFLY", "STRANGLE", "STRADDLE", "IRON_FLY", "DECAY")):
            return "NEUTRAL"
        if "BULL" in code_u or "LONG_CALL" in code_u:
            return "BULLISH"
        if "BEAR" in code_u or "LONG_PUT" in code_u:
            return "BEARISH"
        sym_u = head.trading_symbol.upper()
        side_u = str(snap.get("side") or "BUY").upper()
        if sym_u.endswith("CE"):
            return "BULLISH" if side_u == "BUY" else "BEARISH"
        if sym_u.endswith("PE"):
            return "BEARISH" if side_u == "BUY" else "BULLISH"
        return "NEUTRAL"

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
        matched_tr = next(
            (
                tr
                for tr in trades_by_sym.get(an.instrument.upper(), [])
                if tr["entry_ts"] is not None
                and 0.0 <= (tr["entry_ts"] - an.created_at).total_seconds() <= 3600.0
            ),
            None,
        )
        if matched_tr is None:
            continue
        trade_dir = _infer_trade_direction(matched_tr)
        pnl_val = float(matched_tr["net_pnl"])
        if pnl_val == 0.0:
            continue

        bucket = agent_stats.setdefault(ao.agent_key, {"calls": 0, "hits": 0, "vetoes": 0, "veto_saves": 0})
        vetoed_codes = {str(c).upper() for c in (payload.get("vetoed_strategy_codes") or []) if c}
        verdict = str(payload.get("validation_verdict") or "").upper()
        if matched_tr["strategy_code"] in vetoed_codes or verdict == "REJECT":
            bucket["vetoes"] += 1
            if pnl_val < 0.0:
                bucket["veto_saves"] += 1

        if bias in {"BULLISH", "BEARISH"} and trade_dir in {"BULLISH", "BEARISH"}:
            is_hit = (bias == trade_dir and pnl_val > 0.0) or (bias != trade_dir and pnl_val < 0.0)
            bucket["calls"] += 1
            if is_hit:
                bucket["hits"] += 1
        elif bias == "NEUTRAL" and trade_dir == "NEUTRAL":
            bucket["calls"] += 1
            if pnl_val > 0.0:
                bucket["hits"] += 1

    settings = get_settings()
    min_calls = max(5, int(settings.agent_advisory_min_calls))
    min_hit_rate = float(settings.agent_advisory_min_hit_rate_pct)
    agent_rows: list[dict[str, Any]] = []
    adaptive_agent_weights: dict[str, float] = {}
    advisory_only_agents: list[str] = []
    for agent_key, st in sorted(agent_stats.items()):
        calls = st["calls"]
        hit_rate = round((st["hits"] / calls) * 100.0, 1) if calls > 0 else 50.0
        veto_prec = round((st["veto_saves"] / st["vetoes"]) * 100.0, 1) if st["vetoes"] > 0 else None
        below_hit_baseline = calls >= min_calls and hit_rate < min_hit_rate
        below_veto_baseline = (
            st["vetoes"] >= max(6, min_calls // 2) and veto_prec is not None and veto_prec < 45.0
        )
        advisory_only = bool(below_hit_baseline or below_veto_baseline)
        status_tier = "ADVISORY_ONLY" if advisory_only else ("ACTIVE" if calls >= min_calls else "CALIBRATING")
        mult = 1.0
        if advisory_only:
            mult = 0.25
            advisory_only_agents.append(agent_key)
        elif calls >= min_calls:
            mult = round(max(0.60, min(1.40, 1.0 + ((hit_rate - min_hit_rate) / 100.0))), 2)
        adaptive_agent_weights[agent_key] = mult
        agent_rows.append(
            {
                "agent_key": agent_key,
                "directional_calls": calls,
                "winning_calls": st["hits"],
                "hit_rate_pct": hit_rate,
                "vetoes_issued": st["vetoes"],
                "veto_saves": st["veto_saves"],
                "veto_precision_pct": veto_prec,
                "adaptive_weight_multiplier": mult,
                "advisory_only": advisory_only,
                "status_tier": status_tier,
                "baseline_hit_rate_pct": min_hit_rate,
            }
        )

    return {
        "lookback_days": lookback_days,
        "sample_trades": len(logical_trades),
        "adaptive_ready": len(logical_trades) >= 8,
        "strategies": strategy_rows,
        "by_strategy_regime": pair_rows[:25],
        "quarantined_pairs": quarantined_pairs,
        "agents": agent_rows,
        "advisory_only_agents": advisory_only_agents,
        "calibration_by_strategy": calibration_by_strategy,
        "adaptive_agent_weights": adaptive_agent_weights,
    }
