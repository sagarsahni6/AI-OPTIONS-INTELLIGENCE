from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.learning import compute_learning_scoreboard
from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.ai.schemas.analysis import canonical_strategy_code
from app.analytics.service import AnalyticsService
from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter
from app.core.cache import shared_cache
from app.core.config import TradingMode, get_settings
from app.core.exceptions import SafetyViolationError
from app.core.locks import acquire_sqlite_write_lock
from app.core.logging import get_logger
from app.core.market_session import get_nse_market_status
from app.core.time_utils import (
    IST,
    NSE_0DTE_ENTRY_CUTOFF,
    NSE_MARKET_CLOSE,
    format_ist_iso,
    to_ist,
    to_utc,
    utc_now,
)
from app.intel.market_pulse import get_market_pulse
from app.intel.service import is_event_risk_active
from app.models.ai import AIAgentOutput, AIAnalysis
from app.models.paper import PaperAccount, PaperPosition
from app.models.risk import DailyRiskSnapshot, RiskProfile
from app.models.strategy import StrategyTemplate, StrategyVersion
from app.models.system import AuditLog
from app.models.user import User, UserSetting
from app.notifications.service import NotificationService, NotificationType
from app.paper_trading.engine import PaperTradingEngine
from app.risk.exit_discipline import evaluate_0dte_flatten_due, evaluate_monthly_roll_exit
from app.risk.kill_switch import count_open_baskets, get_or_create_risk_profile
from app.risk.portfolio_guard import (
    evaluate_portfolio_entry_guard,
    get_correlation_matrix_safe,
)
from app.risk.profit_gates import (
    apply_due_risk_limit_updates,
    classify_strategy_sleeve,
    compute_drawdown_ladder_state,
    compute_portfolio_heat_summary,
    compute_strategy_expectancy_stats,
    evaluate_net_expectancy_hurdle,
    evaluate_portfolio_stress_panel,
    evaluate_short_vol_event_blackout,
    is_short_vol_strategy,
    resolve_ev_hurdle_ratio,
)
from app.risk.sizing import calculate_kelly_and_vix_adjusted_lots
from app.risk.state import compute_live_risk_state
from app.shadow.service import (
    mark_executed as shadow_mark_executed,
)
from app.shadow.service import (
    record_generated_candidates as shadow_record_candidates,
)
from app.shadow.service import (
    settle_due_candidates as shadow_settle_due,
)
from app.strategies.registry import STRATEGY_BY_CODE
from app.websocket.hub import publish_ws_event

logger = get_logger(__name__)

_USER_AUTO_LOCKS: dict[uuid.UUID, asyncio.Lock] = {}


def _get_user_auto_lock(user_id: uuid.UUID) -> asyncio.Lock:
    lock = _USER_AUTO_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _USER_AUTO_LOCKS[user_id] = lock
    return lock


CREDIT_STRATEGY_CODES = {
    "OI_WALL_CREDIT_SPREAD",
    "BULL_PUT_SPREAD",
    "BEAR_CALL_SPREAD",
    "IRON_CONDOR",
    "IRON_BUTTERFLY",
    "SWING_THETA_CONDOR",
    "MAX_PAIN_IRON_FLY",
    "EXPIRY_ZERO_DTE_DECAY",
    "DEFINED_RISK_STRANGLE",
    "SKEWED_IV_CREDIT_SPREAD",
    "MEAN_REVERSION_VWAP_CONDOR",
}

AUTO_TRADE_CONFIG_KEY = "paper_auto_trade_config"
AUTO_TRADE_STATE_KEY = "paper_auto_trade_state"

DEFAULT_AUTO_WATCHLIST = [
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "RELIANCE",
    "TCS",
    "HDFCBANK",
    "INFY",
    "ICICIBANK",
]

# This config is paper-only by construction (key paper_auto_trade_config;
# _maybe_auto_trade_for_user_locked refuses non-PAPER / live-enabled mode),
# so its defaults ARE the paper calibration: quality floor 65 (typical
# quality scores run 62-75, so the old >80 default rejected nearly every
# candidate) and AI alignment advisory-not-blocking. Explicitly saved user
# values still win via _normalize_config; live gates are untouched.
DEFAULT_AUTO_TRADE_CONFIG: dict[str, Any] = {
    "enabled": False,
    "min_confidence": 65.0,
    "allow_ai_signals": True,
    "allow_strategy_signals": True,
    "holding_mode": "INTRADAY",
    "max_trades_per_scan": 2,
    "require_ai_alignment": False,
    "min_reward_to_risk": 1.2,
    "min_credit_reward_to_risk": 0.30,
    "require_ev_positive": True,
    "paper_research_mode": False,
    "min_liquidity_score": 25.0,
    "lot_sizing_mode": "CONFIDENCE_SCALED",
    "max_lots_per_trade": 2,
    "max_daily_auto_trades": 4,
    "cooldown_minutes": 15,
    "drawdown_pause_pct": 60.0,
    "trailing_sl_pct": 15.0,
    "auto_exit_on_time_stop": True,
    "auto_exit_on_ai_reversal": True,
    "avoid_opening_closing_window": True,
    "partial_scale_out_enabled": True,
    "auto_roll_untested_wings": False,
    "avoid_midday_chop_ist": True,
    "max_correlated_positions": 1,
    "enable_vix_kelly_sizing": True,
    "scan_watchlist": list(DEFAULT_AUTO_WATCHLIST),
}


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        return max(lo, min(hi, float(val)))
    except (TypeError, ValueError):
        return default


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


def _normalize_watchlist(raw_list: Any) -> list[str]:
    if not isinstance(raw_list, list):
        return list(DEFAULT_AUTO_WATCHLIST)
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        sym = str(item or "").strip().upper()
        if sym and sym.replace("-", "").replace("&", "").isalnum() and sym not in seen:
            seen.add(sym)
            cleaned.append(sym)
    return cleaned[:75] if cleaned else list(DEFAULT_AUTO_WATCHLIST)


def _normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(DEFAULT_AUTO_TRADE_CONFIG)
    if not isinstance(raw, dict):
        return data

    for bool_key in (
        "enabled",
        "allow_ai_signals",
        "allow_strategy_signals",
        "require_ai_alignment",
        "auto_exit_on_time_stop",
        "auto_exit_on_ai_reversal",
        "avoid_opening_closing_window",
        "partial_scale_out_enabled",
        "auto_roll_untested_wings",
        "avoid_midday_chop_ist",
        "enable_vix_kelly_sizing",
        "require_ev_positive",
        "paper_research_mode",
    ):
        if bool_key in raw:
            data[bool_key] = bool(raw[bool_key])

    if "min_confidence" in raw:
        data["min_confidence"] = _clamp_float(raw["min_confidence"], 65.0, 50.0, 99.0)
    if raw.get("holding_mode") in {"INTRADAY", "SWING"}:
        data["holding_mode"] = str(raw["holding_mode"])
    if "max_trades_per_scan" in raw:
        data["max_trades_per_scan"] = _clamp_int(raw["max_trades_per_scan"], 2, 1, 5)
    if "min_reward_to_risk" in raw:
        data["min_reward_to_risk"] = _clamp_float(raw["min_reward_to_risk"], 1.2, 0.5, 5.0)
    if "min_credit_reward_to_risk" in raw:
        data["min_credit_reward_to_risk"] = _clamp_float(raw["min_credit_reward_to_risk"], 0.30, 0.15, 2.0)
    if "min_liquidity_score" in raw:
        data["min_liquidity_score"] = _clamp_float(raw["min_liquidity_score"], 25.0, 0.0, 95.0)
    if raw.get("lot_sizing_mode") in {"FIXED_1_LOT", "RISK_BUDGET", "CONFIDENCE_SCALED"}:
        data["lot_sizing_mode"] = str(raw["lot_sizing_mode"])
    if "max_lots_per_trade" in raw:
        data["max_lots_per_trade"] = _clamp_int(raw["max_lots_per_trade"], 2, 1, 10)
    if "max_daily_auto_trades" in raw:
        data["max_daily_auto_trades"] = _clamp_int(raw["max_daily_auto_trades"], 4, 1, 30)
    if "max_correlated_positions" in raw:
        data["max_correlated_positions"] = _clamp_int(raw["max_correlated_positions"], 1, 1, 5)
    if "cooldown_minutes" in raw:
        data["cooldown_minutes"] = _clamp_int(raw["cooldown_minutes"], 15, 0, 120)
    if "drawdown_pause_pct" in raw:
        data["drawdown_pause_pct"] = _clamp_float(raw["drawdown_pause_pct"], 60.0, 10.0, 100.0)
    if "trailing_sl_pct" in raw:
        data["trailing_sl_pct"] = _clamp_float(raw["trailing_sl_pct"], 15.0, 3.0, 50.0)
    if "scan_watchlist" in raw:
        data["scan_watchlist"] = _normalize_watchlist(raw["scan_watchlist"])
    return data


async def _upsert_user_setting(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    setting_key: str,
    setting_value: dict[str, Any],
) -> UserSetting:
    row = await db.scalar(
        select(UserSetting).where(
            UserSetting.user_id == user_id,
            UserSetting.setting_key == setting_key,
        )
    )
    if row is None:
        row = UserSetting(user_id=user_id, setting_key=setting_key, setting_value=setting_value)
        db.add(row)
    else:
        row.setting_value = setting_value
    await db.flush()
    return row


async def get_auto_trade_config(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    row = await db.scalar(
        select(UserSetting).where(
            UserSetting.user_id == user_id,
            UserSetting.setting_key == AUTO_TRADE_CONFIG_KEY,
        )
    )
    return _normalize_config(row.setting_value if row else None)


async def update_auto_trade_config(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    updates: dict[str, Any],
) -> dict[str, Any]:
    current = await get_auto_trade_config(db, user_id)
    merged = _normalize_config({**current, **{k: v for k, v in updates.items() if v is not None}})
    await _upsert_user_setting(
        db,
        user_id=user_id,
        setting_key=AUTO_TRADE_CONFIG_KEY,
        setting_value=merged,
    )
    await record_audit_log(
        db,
        action="PAPER_AUTO_TRADE_CONFIG_UPDATED",
        resource_type="user_setting",
        actor_user_id=user_id,
        details=merged,
    )
    async with acquire_sqlite_write_lock(db):
        await db.commit()
    return merged


async def _count_today_auto_trades(db: AsyncSession, user_id: uuid.UUID, now: datetime) -> int:
    ist_date = to_ist(now).date()
    start_ist = datetime.combine(ist_date, time(0, 0), tzinfo=IST)
    start_utc = to_utc(start_ist)
    rows = (
        await db.scalars(
            select(AuditLog.id).where(
                AuditLog.actor_user_id == user_id,
                AuditLog.action == "PAPER_AUTO_TRADE_EXECUTED",
                AuditLog.occurred_at >= start_utc,
            )
        )
    ).all()
    return len(rows)


async def _compute_cooldown_map(
    db: AsyncSession,
    *,
    acc_id: uuid.UUID,
    cooldown_minutes: int,
    now: datetime,
) -> dict[str, int]:
    if cooldown_minutes <= 0:
        return {}
    cutoff = now - timedelta(minutes=cooldown_minutes)
    closed_rows = (
        await db.scalars(
            select(PaperPosition)
            .where(
                PaperPosition.paper_account_id == acc_id,
                PaperPosition.status == "CLOSED",
                PaperPosition.closed_at.is_not(None),
                PaperPosition.closed_at >= cutoff,
            )
            .order_by(desc(PaperPosition.closed_at))
        )
    ).all()
    cooldowns: dict[str, int] = {}
    now_utc = to_utc(now)
    for pos in closed_rows:
        if (pos.strategy_code or "").upper() == "MANUAL_PAPER":
            continue
        sym = (pos.underlying_name or "").upper()
        if not sym or sym in cooldowns or pos.closed_at is None:
            continue
        elapsed_min = max(0.0, (now_utc - to_utc(pos.closed_at)).total_seconds() / 60.0)
        remaining = int(max(1, round(cooldown_minutes - elapsed_min)))
        cooldowns[sym] = remaining
    return cooldowns


async def _load_strategy_holding_limits(db: AsyncSession) -> dict[str, int]:
    rows = (
        await db.execute(
            select(StrategyTemplate.strategy_code, StrategyVersion.max_holding_minutes).join(
                StrategyVersion, StrategyVersion.template_id == StrategyTemplate.id
            )
        )
    ).all()
    return {str(code).upper(): int(mins) for code, mins in rows if mins and int(mins) > 0}


def _extract_ai_strategy_preferences(
    agent_outputs: dict[str, Any] | None,
    analysis_cands: list[Any],
    opp: dict[str, Any] | None = None,
    gate_diagnostics: dict[str, Any] | None = None,
) -> tuple[set[str], list[str]]:
    """Extract AI-vetoed strategy codes and ordered preferred strategy codes.

    Veto source of truth is the analysis's persisted
    ``gate_diagnostics.agent_vetoed_codes`` (the pipeline union of validator,
    strategy, microstructure_trap, portfolio_exposure and risk vetoes, with
    demotion/grounding handling already applied). Re-deriving from a subset
    of agents here previously dropped microstructure/portfolio vetoes at
    execution. The full five-agent union is only a fallback for payloads
    without gate diagnostics. All codes are canonicalised so case/punctuation
    variance can never bypass a veto. Risk vetoes stand even when the
    validator recommends the same code.
    """
    outputs = agent_outputs or {}

    def _canon_codes(raw_codes: Any) -> set[str]:
        return {c for c in (canonical_strategy_code(x) for x in (raw_codes or [])) if c}

    gate = gate_diagnostics if isinstance(gate_diagnostics, dict) else None
    if gate is not None and "agent_vetoed_codes" in gate:
        vetoed = _canon_codes(gate.get("agent_vetoed_codes"))
    else:
        vetoed = set()
        for agent_key in (
            "independent_validation",
            "strategy",
            "microstructure_trap",
            "portfolio_exposure",
            "risk",
        ):
            vetoed |= _canon_codes((outputs.get(agent_key) or {}).get("vetoed_strategy_codes"))

    val_rec = canonical_strategy_code((outputs.get("independent_validation") or {}).get("recommended_strategy_code"))
    strat_rec = canonical_strategy_code((outputs.get("strategy") or {}).get("recommended_strategy_code"))
    opp_rec = canonical_strategy_code((opp or {}).get("strategy_code"))

    ordered: list[str] = []
    for code in (val_rec, strat_rec, opp_rec):
        if code and code not in vetoed and code not in ordered:
            ordered.append(code)
    for item in analysis_cands or []:
        if isinstance(item, dict):
            code = canonical_strategy_code(item.get("strategy_code"))
            if code and code not in vetoed and code not in ordered:
                ordered.append(code)
    return vetoed, ordered


async def _load_recent_ai_map(
    db: AsyncSession,
    *,
    ai_results: list[dict[str, Any]] | None,
    now: datetime,
    max_age_minutes: int = 30,
) -> dict[str, dict[str, Any]]:
    ai_map: dict[str, dict[str, Any]] = {}
    for item in ai_results or []:
        analysis = item.get("analysis") or {}
        sym = str(analysis.get("instrument") or "").upper()
        if not sym:
            continue
        risk_flags = [str(f).upper() for f in (analysis.get("risk_flags") or [])]
        verdict = str(item.get("validation_verdict") or "").upper()
        is_degraded = "NIM_OFFLINE_DEGRADED" in risk_flags
        strat_cands = list(analysis.get("strategy_candidates") or [])
        opp = dict(item.get("opportunity") or {})
        vetoed_codes, rec_codes = _extract_ai_strategy_preferences(
            item.get("agent_outputs"), strat_cands, opp, gate_diagnostics=item.get("gate_diagnostics")
        )
        ai_map[sym] = {
            "decision": str(analysis.get("decision") or "WAIT").upper(),
            "bias": str(analysis.get("bias") or "NEUTRAL").upper(),
            "confidence": float(analysis.get("confidence") or 0.0),
            "market_regime": str(analysis.get("market_regime") or "UNKNOWN").upper(),
            "data_quality": str(analysis.get("data_quality") or "VALID").upper(),
            "validation_verdict": verdict or None,
            "is_degraded": is_degraded,
            "strategy_candidates": strat_cands,
            "opportunity": opp,
            "vetoed_strategy_codes": vetoed_codes,
            "recommended_codes": rec_codes,
            "gate_diagnostics": dict(analysis.get("gate_diagnostics") or {}),
            "from_live_scan": True,
        }

    cutoff = to_utc(now) - timedelta(minutes=max_age_minutes)
    db_rows = (
        await db.scalars(
            select(AIAnalysis).where(AIAnalysis.created_at >= cutoff).order_by(desc(AIAnalysis.created_at)).limit(40)
        )
    ).all()
    missing_run_ids = [
        r.run_id for r in db_rows if r.instrument and str(r.instrument).upper() not in ai_map and r.run_id
    ]
    outputs_by_run: dict[uuid.UUID, dict[str, Any]] = {}
    if missing_run_ids:
        agent_rows = (
            await db.scalars(
                select(AIAgentOutput).where(
                    AIAgentOutput.run_id.in_(missing_run_ids),
                    AIAgentOutput.agent_key.in_(
                        [
                            "independent_validation",
                            "strategy",
                            "microstructure_trap",
                            "portfolio_exposure",
                            "risk",
                        ]
                    ),
                )
            )
        ).all()
        for arow in agent_rows:
            outputs_by_run.setdefault(arow.run_id, {})[arow.agent_key] = dict(arow.output_payload or {})

    for row in db_rows:
        sym = str(row.instrument or "").upper()
        if not sym or sym in ai_map:
            continue
        payload = row.structured_payload or {}
        risk_flags = [str(f).upper() for f in (payload.get("risk_flags") or [])]
        strat_cands = list(payload.get("strategy_candidates") or [])
        run_agents = outputs_by_run.get(row.run_id) or {}
        val_verdict = (run_agents.get("independent_validation") or {}).get("validation_verdict")
        vetoed_codes, rec_codes = _extract_ai_strategy_preferences(
            run_agents, strat_cands, {}, gate_diagnostics=payload.get("gate_diagnostics")
        )
        ai_map[sym] = {
            "decision": str(row.decision or "WAIT").upper(),
            "bias": str(row.bias or "NEUTRAL").upper(),
            "confidence": float(row.confidence or 0),
            "market_regime": str(row.market_regime or "UNKNOWN").upper(),
            "data_quality": str(row.data_quality or "VALID").upper(),
            "validation_verdict": str(val_verdict).upper() if val_verdict else None,
            "is_degraded": "NIM_OFFLINE_DEGRADED" in risk_flags,
            "strategy_candidates": strat_cands,
            "opportunity": {},
            "vetoed_strategy_codes": vetoed_codes,
            "recommended_codes": rec_codes,
            "gate_diagnostics": dict(payload.get("gate_diagnostics") or {}),
            "from_live_scan": False,
        }
    return ai_map


def _build_action_entry(
    *,
    instrument: str,
    strategy_code: str,
    source: str,
    score_pct: float,
    status: str,
    reason: str,
) -> dict[str, Any]:
    now = utc_now()
    return {
        "instrument": instrument,
        "strategy_code": strategy_code,
        "source": source,
        "score_pct": round(score_pct, 2),
        "status": status,
        "reason": reason,
        "ts_utc": now.isoformat(),
        "ts_ist": format_ist_iso(now),
    }


def _infer_position_bias(positions: list[PaperPosition]) -> str | None:
    """Infer directional bias (BULLISH / BEARISH) for directional single-leg/vertical trades."""
    if not positions:
        return None
    strat = (positions[0].strategy_code or "").upper()
    if any(tag in strat for tag in ("CONDOR", "BUTTERFLY", "STRANGLE", "NEUTRAL")):
        return None
    if len(positions) == 1:
        p = positions[0]
        sym = p.trading_symbol.upper()
        is_buy = p.side.upper() == "BUY"
        if sym.endswith("CE"):
            return "BULLISH" if is_buy else "BEARISH"
        if sym.endswith("PE"):
            return "BEARISH" if is_buy else "BULLISH"
        return "BULLISH" if is_buy else "BEARISH"
    if "BULL" in strat:
        return "BULLISH"
    if "BEAR" in strat:
        return "BEARISH"
    return None


def _compute_drawdown_used_pct(
    *,
    realized_today: Decimal,
    open_mtm: Decimal,
    daily_limit_inr: Decimal,
) -> float:
    if daily_limit_inr <= Decimal("0"):
        return 0.0
    day_loss = max(Decimal("0.00"), -(realized_today + open_mtm))
    return float(day_loss / daily_limit_inr * Decimal("100"))


def _is_gamma_blast_repinned(
    *,
    pos_bias: str | None,
    chain: dict[str, Any],
    indicators: Any,
) -> tuple[bool, str]:
    """Detect early Gamma Blast invalidation when spot loses VWAP and Gamma Flip / OI wall re-pins."""
    if pos_bias not in {"BULLISH", "BEARISH"}:
        return False, ""
    spot_raw = chain.get("spot_price") or getattr(indicators, "latest_close", None)
    vwap_raw = getattr(indicators, "vwap", None)
    if spot_raw is None or vwap_raw is None:
        return False, ""
    try:
        spot_f = float(spot_raw)
        vwap_f = float(vwap_raw)
    except (TypeError, ValueError):
        return False, ""
    if spot_f <= 0 or vwap_f <= 0:
        return False, ""

    flip_raw = chain.get("gamma_flip_strike")
    flip_f = float(flip_raw) if flip_raw is not None else None

    if pos_bias == "BULLISH" and spot_f < vwap_f * 0.999:
        flip_lost = flip_f is not None and spot_f < flip_f
        res_k = chain.get("oi_resistance_strike")
        wall_repinned = False
        for row in chain.get("strikes") or []:
            if res_k and str(row.get("strike_price")) == str(res_k):
                ce = row.get("CE") or {}
                if ce.get("oi_buildup") == "SHORT_BUILDUP" or (
                    ce.get("rolling_oi_change") is not None and int(ce["rolling_oi_change"]) > 0
                ):
                    wall_repinned = True
        if flip_lost or wall_repinned:
            return True, f"Gamma Blast invalidated: spot {spot_f:.2f} lost VWAP {vwap_f:.2f} with re-pin/flip loss"

    if pos_bias == "BEARISH" and spot_f > vwap_f * 1.001:
        flip_lost = flip_f is not None and spot_f > flip_f
        sup_k = chain.get("oi_support_strike")
        wall_repinned = False
        for row in chain.get("strikes") or []:
            if sup_k and str(row.get("strike_price")) == str(sup_k):
                pe = row.get("PE") or {}
                if pe.get("oi_buildup") == "SHORT_BUILDUP" or (
                    pe.get("rolling_oi_change") is not None and int(pe["rolling_oi_change"]) > 0
                ):
                    wall_repinned = True
        if flip_lost or wall_repinned:
            return True, f"Gamma Blast invalidated: spot {spot_f:.2f} reclaimed VWAP {vwap_f:.2f} with re-pin/flip loss"

    return False, ""


async def _evaluate_position_guardian(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
    sym: str,
    strat: str,
    h_mode: str,
    b_id: uuid.UUID | None,
    legs: list[PaperPosition],
    age_minutes: float,
    trigger_source: str,
    paper_engine: PaperTradingEngine,
) -> tuple[str | None, str, str, list[dict[str, Any]]]:
    """Run event-triggered Position Guardian only when structural invalidation or >=45% SL drawdown occurs."""
    if age_minutes < 5.0 or h_mode == "SWING":
        return None, "", "", []

    head = legs[0]
    net_mtm = sum((leg.unrealized_pnl_inr for leg in legs), Decimal("0.00"))
    b_sl = next((leg.basket_stop_loss_inr for leg in legs if leg.basket_stop_loss_inr is not None), None)
    b_tgt = next((leg.basket_target_inr for leg in legs if leg.basket_target_inr is not None), None)
    drawdown_trigger = bool(b_sl is not None and b_sl < Decimal("0") and net_mtm <= b_sl * Decimal("0.45"))

    pos_bias = _infer_position_bias(legs)
    ind_now: Any = None
    structural_invalidated = False
    struct_reason = ""
    if pos_bias in {"BULLISH", "BEARISH"} and (net_mtm < Decimal("0.00") or drawdown_trigger):
        regime_cache_key = f"guardian:regime:{sym}"
        cached_struct = await shared_cache.get_json(regime_cache_key)
        if cached_struct is None:
            try:
                _reg_now, ind_now = await AnalyticsService(broker).get_market_regime(db, sym, timeframe="5m")
                spot_v = float(getattr(ind_now, "latest_close", 0) or 0)
                vwap_v = float(getattr(ind_now, "vwap", 0) or 0)
                st_v = str(getattr(ind_now, "supertrend_direction", "UNAVAILABLE") or "UNAVAILABLE").upper()
                cached_struct = {"spot": spot_v, "vwap": vwap_v, "supertrend": st_v}
                await shared_cache.set_json(regime_cache_key, cached_struct, ttl_seconds=60)
            except Exception:
                cached_struct = None
        if isinstance(cached_struct, dict):
            spot_v = float(cached_struct.get("spot") or 0)
            vwap_v = float(cached_struct.get("vwap") or 0)
            st_v = str(cached_struct.get("supertrend") or "UNAVAILABLE").upper()
            if spot_v > 0 and vwap_v > 0 and st_v in {"BULLISH", "BEARISH"} and st_v != pos_bias:
                if pos_bias == "BULLISH" and spot_v < vwap_v * 0.9985:
                    structural_invalidated = True
                    struct_reason = f"Spot {spot_v:.2f} broke below VWAP {vwap_v:.2f} with BEARISH SuperTrend"
                elif pos_bias == "BEARISH" and spot_v > vwap_v * 1.0015:
                    structural_invalidated = True
                    struct_reason = f"Spot {spot_v:.2f} broke above VWAP {vwap_v:.2f} with BULLISH SuperTrend"

    if not (structural_invalidated or drawdown_trigger):
        return None, "", "", []

    throttle_key = f"guardian_cooldown:{b_id or head.id}"
    if await shared_cache.get_json(throttle_key) is not None:
        return None, "", "", []
    await shared_cache.set_json(throttle_key, {"checked": True}, ttl_seconds=120)

    guardian_res = await MultiAgentOrchestrator(broker).run_position_guardian(
        db,
        open_position_context={
            "underlying": sym,
            "strategy_code": strat,
            "position_bias": pos_bias or "NEUTRAL",
            "holding_mode": h_mode,
            "age_minutes": round(age_minutes, 1),
            "net_mtm_inr": float(net_mtm),
            "basket_stop_loss_inr": float(b_sl) if b_sl is not None else None,
            "basket_target_inr": float(b_tgt) if b_tgt is not None else None,
            "drawdown_trigger": drawdown_trigger,
            "structural_invalidated": structural_invalidated,
            "structural_detail": struct_reason,
            "legs": [
                {
                    "symbol": leg.trading_symbol,
                    "side": leg.side,
                    "quantity": leg.quantity,
                    "entry": float(leg.average_entry_price),
                    "current": float(leg.current_price),
                    "mtm_inr": float(leg.unrealized_pnl_inr),
                }
                for leg in legs
            ],
        },
    )
    g_action = str(guardian_res.get("guardian_action") or "HOLD").upper()
    g_summary = str(guardian_res.get("summary") or struct_reason or "Position Guardian risk review")
    actions_out: list[dict[str, Any]] = []

    if g_action == "EXIT_INVALIDATED":
        return "GUARDIAN_EXIT_INVALIDATED", "GUARDIAN_EXIT_INVALIDATED", g_summary, actions_out

    if (
        g_action == "PARTIAL_SCALE_OUT"
        and b_id is None
        and not head.partial_exit_taken
        and head.quantity >= 2 * max(1, head.lot_size)
    ):
        try:
            scaled = await paper_engine.partial_exit_position(db, user_id=user_id, position_id=head.id)
            actions_out.append(
                _build_action_entry(
                    instrument=sym,
                    strategy_code=strat,
                    source=trigger_source,
                    score_pct=float(guardian_res.get("confidence") or 0),
                    status="PARTIAL_SCALE_OUT",
                    reason=f"Position Guardian scaled out 50% ({scaled['exited_quantity']} qty): {g_summary}",
                )
            )
        except Exception:
            pass
    elif g_action == "TIGHTEN_TRAIL":
        changed = False
        if b_id is not None and b_sl is not None and b_sl < Decimal("0"):
            tightened_sl = (b_sl * Decimal("0.65")).quantize(Decimal("0.01"))
            if net_mtm > Decimal("0"):
                tightened_sl = max(Decimal("0.00"), (net_mtm * Decimal("0.35")).quantize(Decimal("0.01")))
            if tightened_sl > b_sl and net_mtm > tightened_sl:
                for leg in legs:
                    leg.basket_stop_loss_inr = tightened_sl
                changed = True
        elif b_id is None:
            new_pct = min(head.trailing_sl_pct or Decimal("12.00"), Decimal("8.50"))
            if head.trailing_sl_pct is None or new_pct < head.trailing_sl_pct:
                head.trailing_sl_pct = new_pct
                changed = True
        if changed:
            await db.flush()
            actions_out.append(
                _build_action_entry(
                    instrument=sym,
                    strategy_code=strat,
                    source=trigger_source,
                    score_pct=float(guardian_res.get("confidence") or 0),
                    status="GUARDIAN_TIGHTEN_TRAIL",
                    reason=f"Position Guardian tightened SL/trail: {g_summary}",
                )
            )

    return None, "", "", actions_out


async def manage_open_auto_positions(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user: User | None = None,
    user_id: uuid.UUID | None = None,
    ai_results: list[dict[str, Any]] | None = None,
    trigger_source: str = "MONITOR",
    now_override_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Enforce strategy time-stops and AI reversal exits on autonomous paper positions."""
    uid = user_id if user_id is not None else (user.id if user is not None else None)
    if uid is None:
        raise ValueError("user or user_id is required")
    config = await get_auto_trade_config(db, uid)
    if not config.get("enabled"):
        return []

    settings = get_settings()
    if settings.trading_mode != TradingMode.PAPER or settings.live_execution_enabled:
        return []
    if settings.environment != "test" and not get_nse_market_status(now_override_utc or utc_now()).monitors_active:
        return []

    acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == uid))
    if acc is None:
        return []
    open_rows = list(
        (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
    )
    if not open_rows:
        return []

    now = now_override_utc or utc_now()
    now_utc = to_utc(now)
    holding_limits = await _load_strategy_holding_limits(db) if config.get("auto_exit_on_time_stop") else {}
    ai_map = (
        await _load_recent_ai_map(db, ai_results=ai_results, now=now, max_age_minutes=12)
        if config.get("auto_exit_on_ai_reversal")
        else {}
    )

    # Group into single positions or multi-leg baskets cleanly
    units: list[tuple[uuid.UUID | None, list[PaperPosition]]] = []
    baskets: dict[uuid.UUID, list[PaperPosition]] = {}
    for pos in open_rows:
        if (pos.strategy_code or "").upper() == "MANUAL_PAPER":
            continue
        if pos.basket_id is not None:
            baskets.setdefault(pos.basket_id, []).append(pos)
        else:
            units.append((None, [pos]))
    for basket_key, legs in baskets.items():
        units.append((basket_key, legs))

    paper_engine = PaperTradingEngine(broker)
    notifier = NotificationService()
    lifecycle_actions: list[dict[str, Any]] = []

    for b_id, legs in units:
        head = legs[0]
        sym = (head.underlying_name or head.trading_symbol[:6]).upper()
        strat = (head.strategy_code or "AUTO_PAPER").upper()
        h_mode = (head.holding_mode or "INTRADAY").upper()
        opened_utc = to_utc(head.opened_at)
        age_minutes = max(0.0, (now_utc - opened_utc).total_seconds() / 60.0)

        exit_reason: str | None = None
        action_status = "LIFECYCLE_EXIT"
        detail_msg = ""

        if evaluate_0dte_flatten_due(head.expiry_date, to_ist(now)):
            exit_reason = "ZERO_DTE_1515_FLATTEN"
            action_status = "ZERO_DTE_1515_FLATTEN"
            detail_msg = "Mandatory 15:15 IST 0DTE flatten executed"
        elif config.get("auto_exit_on_time_stop") and h_mode != "SWING":
            max_mins = holding_limits.get(strat)
            if max_mins is not None and max_mins <= 360 and age_minutes >= max_mins:
                exit_reason = "TIME_STOP_EXPIRED"
                action_status = "TIME_STOP_EXPIRED"
                detail_msg = (
                    f"{strat} exceeded max intraday holding window ({int(age_minutes)}m >= {max_mins}m); freeing slot"
                )

        if exit_reason is None and h_mode == "SWING":
            net_u_mtm = sum((leg.unrealized_pnl_inr for leg in legs), Decimal("0.00"))
            roll_reason = evaluate_monthly_roll_exit(
                holding_mode=h_mode,
                expiry_date=head.expiry_date,
                opened_at_utc=head.opened_at,
                now_ist=to_ist(now),
                net_pnl_inr=net_u_mtm,
                net_credit_inr=sum(
                    (
                        leg.average_entry_price
                        * Decimal(leg.quantity)
                        * (Decimal("1") if leg.side == "SELL" else Decimal("-1"))
                        for leg in legs
                    ),
                    Decimal("0.00"),
                ),
            )
            if roll_reason is not None:
                exit_reason = roll_reason
                action_status = roll_reason
                detail_msg = f"Monthly discipline triggered ({roll_reason})"

        if exit_reason is None and config.get("auto_exit_on_ai_reversal"):
            ai_ctx = ai_map.get(sym)
            pos_bias = _infer_position_bias(legs)
            if ai_ctx is not None:
                ai_dec = ai_ctx["decision"]
                ai_conf = float(ai_ctx["confidence"])
                ai_bias = ai_ctx["bias"]
                rev_min_age = 5.0 if "SCALP" in strat else (20.0 if h_mode == "SWING" else 10.0)
                if ai_dec == "REJECT" and ai_conf >= 70.0 and age_minutes >= 5.0:
                    exit_reason = "AI_REVERSAL_EXIT"
                    action_status = "AI_REVERSAL_EXIT"
                    detail_msg = f"AI independent validation switched to REJECT ({ai_conf:.0f}% conf)"
                elif (
                    age_minutes >= rev_min_age
                    and pos_bias is not None
                    and ai_dec == "CANDIDATE"
                    and ai_conf >= 75.0
                    and ai_bias in {"BULLISH", "BEARISH"}
                    and ai_bias != pos_bias
                ):
                    exit_reason = "AI_REVERSAL_EXIT"
                    action_status = "AI_REVERSAL_EXIT"
                    detail_msg = (
                        f"AI reversal after {int(age_minutes)}m: position={pos_bias}, "
                        f"active AI={ai_bias} ({ai_conf:.0f}% conf)"
                    )

        if exit_reason is None and strat == "EXPIRY_GAMMA_BLAST" and h_mode != "SWING" and age_minutes >= 3.0:
            try:
                gb_analytics = AnalyticsService(broker)
                _reg_now, ind_now = await gb_analytics.get_market_regime(db, sym, timeframe="5m")
                chain_now = await gb_analytics.get_enriched_option_chain(db, sym, include_term_structure=False)
                repin_hit, repin_msg = _is_gamma_blast_repinned(
                    pos_bias=_infer_position_bias(legs),
                    chain=chain_now,
                    indicators=ind_now,
                )
                if repin_hit:
                    exit_reason = "GAMMA_BLAST_REPIN_EXIT"
                    action_status = "GAMMA_BLAST_REPIN_EXIT"
                    detail_msg = repin_msg
            except Exception:
                pass

        if exit_reason is None and ai_results is None:
            g_reason, g_status, g_detail, g_actions = await _evaluate_position_guardian(
                db,
                broker=broker,
                user_id=uid,
                sym=sym,
                strat=strat,
                h_mode=h_mode,
                b_id=b_id,
                legs=legs,
                age_minutes=age_minutes,
                trigger_source=trigger_source,
                paper_engine=paper_engine,
            )
            lifecycle_actions.extend(g_actions)
            if g_reason is not None:
                exit_reason = g_reason
                action_status = g_status
                detail_msg = g_detail

        if exit_reason is None and b_id is None and head.side.upper() == "BUY" and h_mode != "SWING":
            if age_minutes >= 45.0 and not head.breakeven_triggered and strat != "EXPIRY_GAMMA_BLAST":
                deployed_inr = max(1.0, float(head.average_entry_price * head.quantity))
                mtm_val = float(head.unrealized_pnl_inr or 0.0)
                roi_pct = (mtm_val / deployed_inr) * 100.0
                fav_px = float(head.highest_favorable_price or head.average_entry_price)
                entry_f = max(0.05, float(head.average_entry_price))
                fav_expansion_pct = ((fav_px - entry_f) / entry_f) * 100.0
                if -15.0 <= roi_pct <= 8.0 and fav_expansion_pct < 12.0:
                    exit_reason = "THETA_STAGNATION_EXIT"
                    action_status = "THETA_STAGNATION_EXIT"
                    detail_msg = (
                        f"Theta stagnation after {int(age_minutes)}m ({roi_pct:+.1f}% MTM, "
                        f"peak +{fav_expansion_pct:.1f}%): liberating capital from flat option"
                    )

        if exit_reason is None:
            # Post-entry dynamic management: +1R/+1.2R partial scale-out or untested wing rolling
            init_sl_px = (
                head.initial_stop_loss_price if head.initial_stop_loss_price is not None else head.stop_loss_price
            )
            scale_enabled = bool(config.get("partial_scale_out_enabled")) or strat == "EXPIRY_GAMMA_BLAST"
            if (
                b_id is None
                and scale_enabled
                and not head.partial_exit_taken
                and init_sl_px is not None
                and head.quantity >= (2 * max(1, head.lot_size))
            ):
                try:
                    q_now = await broker.get_quote(head.exchange or "NFO", head.symbol_token, head.trading_symbol)
                    cur_px = q_now.ltp
                    init_risk = abs(head.average_entry_price - init_sl_px)
                    is_buy_leg = head.side.upper() == "BUY"
                    scale_r = init_risk * (Decimal("1.2") if strat == "EXPIRY_GAMMA_BLAST" else Decimal("1.0"))
                    hit_scale_r = init_risk > Decimal("0") and (
                        (is_buy_leg and cur_px >= head.average_entry_price + scale_r)
                        or ((not is_buy_leg) and cur_px <= head.average_entry_price - scale_r)
                    )
                    if hit_scale_r:
                        scaled = await paper_engine.partial_exit_position(db, user_id=uid, position_id=head.id)
                        if strat == "EXPIRY_GAMMA_BLAST":
                            head.trailing_sl_pct = min(head.trailing_sl_pct or Decimal("12.00"), Decimal("8.50"))
                            await db.flush()
                        r_tag = "+1.2R" if strat == "EXPIRY_GAMMA_BLAST" else "+1R"
                        s_act = _build_action_entry(
                            instrument=sym,
                            strategy_code=strat,
                            source=trigger_source,
                            score_pct=0.0,
                            status="PARTIAL_SCALE_OUT",
                            reason=(
                                f"Scaled out 50% ({scaled['exited_quantity']} qty) @ {r_tag} · "
                                f"Realized ₹{scaled['net_pnl_inr']} · Runner trailed to breakeven"
                            ),
                        )
                        lifecycle_actions.append(s_act)
                except Exception:
                    pass
            elif (
                b_id is not None
                and len(legs) == 4
                and config.get("auto_roll_untested_wings")
                and head.adjustment_count < 2
                and head.expiry_date is not None
                and head.expiry_date > to_ist(now).date()
            ):
                try:
                    rolled = await paper_engine.roll_untested_wing(db, user_id=uid, basket_id=b_id, shift_steps=1)
                    r_act = _build_action_entry(
                        instrument=sym,
                        strategy_code=strat,
                        source=trigger_source,
                        score_pct=0.0,
                        status="WING_ROLLED",
                        reason=(
                            f"Rolled untested {rolled['rolled_side']} wing from {rolled['old_short_strike']} "
                            f"to {rolled['new_short_strike']}"
                        ),
                    )
                    lifecycle_actions.append(r_act)
                except Exception:
                    pass
            continue

        if b_id is not None:
            closed = await paper_engine.exit_basket(db, user_id=uid, basket_id=b_id, exit_reason=exit_reason)
            pnl_str = str(closed.get("net_pnl_inr", "0.00"))
        else:
            closed = await paper_engine.exit_position(db, user_id=uid, position_id=head.id, exit_reason=exit_reason)
            pnl_str = str(closed.get("net_pnl_inr", "0.00"))

        act = _build_action_entry(
            instrument=sym,
            strategy_code=strat,
            source=trigger_source,
            score_pct=0.0,
            status=action_status,
            reason=f"{detail_msg} · Realized ₹{pnl_str}",
        )
        lifecycle_actions.append(act)
        await notifier.emit(
            db,
            user_id=uid,
            event_type=NotificationType.POSITION_EXITED,
            severity="INFO",
            title=f"Auto Exit ({exit_reason}): {sym}",
            message=f"{strat} closed ({detail_msg}) · Net ₹{pnl_str}",
            dedup_key=f"paper-exit-{head.id}",
            payload={
                "mode": "PAPER",
                "instrument": sym,
                "strategy_code": strat,
                "exit_reason": exit_reason,
                "net_pnl_inr": pnl_str,
            },
        )
        await record_audit_log(
            db,
            action="PAPER_AUTO_TRADE_LIFECYCLE_EXIT",
            resource_type="paper_position",
            actor_user_id=uid,
            details={
                "instrument": sym,
                "strategy_code": strat,
                "exit_reason": exit_reason,
                "detail": detail_msg,
                "closed": closed,
            },
        )

    if lifecycle_actions:
        await _persist_auto_trade_state(
            db,
            uid,
            lifecycle_actions,
            summary=f"Auto-managed {len(lifecycle_actions)} open position(s)",
        )
        async with acquire_sqlite_write_lock(db):
            await db.commit()
        await publish_ws_event(
            f"user:{uid}:positions",
            "PAPER_AUTO_LIFECYCLE_EXIT",
            {"user_id": str(uid), "closed_count": len(lifecycle_actions)},
        )

    return lifecycle_actions


def _compute_target_lots(
    *,
    config: dict[str, Any],
    profile: RiskProfile,
    candidate: dict[str, Any],
    composite_score: float,
    has_ai_confluence: bool,
    available_funds_inr: Decimal,
    remaining_exposure_inr: Decimal,
    consecutive_losses: int,
    drawdown_used_pct: float,
) -> int:
    mode = str(config.get("lot_sizing_mode") or "CONFIDENCE_SCALED")
    max_cap = int(config.get("max_lots_per_trade") or 2)
    if mode == "FIXED_1_LOT" or consecutive_losses >= 1 or drawdown_used_pct >= 40.0:
        target = 1
    else:
        raw_suggested = int(candidate.get("suggested_lots") or 1)
        target = max(1, min(raw_suggested, max_cap))
        if mode == "CONFIDENCE_SCALED" and (composite_score >= 88.0 or (has_ai_confluence and composite_score >= 83.0)):
            target = min(max_cap, max(target, 2) if raw_suggested >= 2 else target)

    margin_per_lot = Decimal(str(candidate.get("estimated_margin_per_lot_inr") or "0"))
    if margin_per_lot > Decimal("0"):
        max_by_funds = int(available_funds_inr // margin_per_lot)
        max_by_exposure = int(max(Decimal("0.00"), remaining_exposure_inr) // margin_per_lot)
        affordable = max(1, min(max_by_funds, max_by_exposure)) if (max_by_funds >= 1 and max_by_exposure >= 1) else 1
        target = min(target, affordable)
    return max(1, min(max_cap, target))


def _effective_trailing_sl_pct(strategy_code: str, base_trailing_sl_pct: Decimal) -> Decimal:
    """Apply tight 12% fast trailing SL for 0-2 DTE Gamma Blast setups."""
    if strategy_code == "EXPIRY_GAMMA_BLAST":
        return min(base_trailing_sl_pct, Decimal("12.00")) if base_trailing_sl_pct > Decimal("0") else Decimal("12.00")
    return base_trailing_sl_pct


async def _execute_candidate_paper(
    db: AsyncSession,
    *,
    paper_engine: PaperTradingEngine,
    user_id: uuid.UUID,
    candidate: dict[str, Any],
    holding_mode: str,
    lots: int,
    trailing_sl_pct: Decimal,
) -> dict[str, Any]:
    legs = list(candidate.get("legs") or [])
    if not legs:
        raise SafetyViolationError("Candidate has no contract legs", code="NO_ELIGIBLE_LEGS")

    strat_code = str(candidate.get("strategy_code") or "AUTO_PAPER")
    eff_trailing_sl = _effective_trailing_sl_pct(strat_code, trailing_sl_pct)
    if len(legs) == 1:
        leg = legs[0]
        if str(leg.get("side") or "").upper() != "BUY":
            raise SafetyViolationError(
                "Single-leg short excluded by defined-risk guardrail",
                code="NAKED_SHORT_BLOCKED",
            )
        sl_px = Decimal(str(candidate["stop_loss_price"])) if candidate.get("stop_loss_price") else None
        tgt_px = Decimal(str(candidate["target_price"])) if candidate.get("target_price") else None
        return await paper_engine.submit_order(
            db,
            user_id=user_id,
            trading_symbol=str(leg["trading_symbol"]),
            side="BUY",
            order_type="MARKET",
            lots=lots,
            stop_loss_price=sl_px,
            target_price=tgt_px,
            trailing_sl_pct=eff_trailing_sl,
            strategy_code=strat_code,
            holding_mode=holding_mode,
        )

    basket_sl: Decimal | None = None
    basket_tgt: Decimal | None = None
    lots_dec = Decimal(lots)
    spec = STRATEGY_BY_CODE.get(strat_code)
    sb = candidate.get("score_breakdown") or {}
    is_credit = (
        strat_code in CREDIT_STRATEGY_CODES
        or (spec is not None and spec.category == "SELLING")
        or (isinstance(sb, dict) and sb.get("category") == "SELLING")
    )

    raw_max_loss = (
        abs(Decimal(str(candidate["max_loss_per_lot_inr"]))) if candidate.get("max_loss_per_lot_inr") else None
    )
    raw_max_profit = (
        abs(Decimal(str(candidate["max_profit_per_lot_inr"]))) if candidate.get("max_profit_per_lot_inr") else None
    )

    if is_credit:
        if raw_max_profit is not None and raw_max_profit > Decimal("0"):
            basket_tgt = (raw_max_profit * Decimal("0.50") * lots_dec).quantize(Decimal("0.01"))
            sl_per_lot = max(Decimal("300.00"), raw_max_profit * Decimal("1.00"))
            if raw_max_loss is not None and raw_max_loss > Decimal("0"):
                sl_per_lot = min(raw_max_loss * Decimal("0.75"), sl_per_lot)
            basket_sl = -(sl_per_lot * lots_dec).quantize(Decimal("0.01"))
        elif raw_max_loss is not None and raw_max_loss > Decimal("0"):
            basket_sl = -(raw_max_loss * Decimal("0.65") * lots_dec).quantize(Decimal("0.01"))
    else:
        if raw_max_loss is not None and raw_max_loss > Decimal("0"):
            if strat_code == "LOW_IV_BB_SQUEEZE_STRADDLE":
                sl_mult = Decimal("1.00")
            elif strat_code == "EXPIRY_GAMMA_BLAST":
                sl_mult = Decimal("0.50")
            else:
                sl_mult = Decimal("0.55")
            basket_sl = -(raw_max_loss * sl_mult * lots_dec).quantize(Decimal("0.01"))
        if raw_max_profit is not None and raw_max_profit > Decimal("0"):
            tgt_frac = Decimal("0.85") if strat_code == "EXPIRY_GAMMA_BLAST" else Decimal("0.75")
            basket_tgt = (raw_max_profit * tgt_frac * lots_dec).quantize(Decimal("0.01"))
        elif basket_sl is not None:
            basket_tgt = (abs(basket_sl) * Decimal("1.50")).quantize(Decimal("0.01"))

    return await paper_engine.submit_basket(
        db,
        user_id=user_id,
        legs=[
            {
                "trading_symbol": str(leg["trading_symbol"]),
                "side": str(leg["side"]).upper(),
                "lots": max(1, int(leg.get("lots") or 1)),
            }
            for leg in legs
        ],
        lots=lots,
        strategy_code=strat_code,
        holding_mode=holding_mode,
        basket_stop_loss_inr=basket_sl,
        basket_target_inr=basket_tgt,
    )


def _is_midday_chop_blocked(
    cand: dict[str, Any],
    *,
    midday_window_active: bool,
    has_conf: bool,
    now_ist: datetime | None,
) -> bool:
    """Return True if candidate is a directional 1-leg buy subject to the midday chop filter."""
    if not midday_window_active:
        return False
    if str(cand.get("direction") or "NEUTRAL").upper() == "NEUTRAL":
        return False
    is_hedged_multi_leg = len(cand.get("legs") or []) >= 2
    if has_conf and is_hedged_multi_leg:
        return False
    gb_meta = (cand.get("score_breakdown") or {}).get("gamma_blast") or {}
    gb_dte = gb_meta.get("dte")
    strat_code = str(cand.get("strategy_code") or "")
    if (
        strat_code == "EXPIRY_GAMMA_BLAST"
        and gb_dte is not None
        and int(gb_dte) <= 1
        and now_ist is not None
        and now_ist.time() >= time(12, 30)
    ):
        return False
    return True


_RESEARCH_RELAXABLE_EV_VETOES = frozenset({"NEGATIVE_EXPECTED_VALUE", "BELOW_EXPECTANCY_HURDLE_15PCT"})


def _extract_paper_research_ev(c: dict[str, Any]) -> float | None:
    raw = c.get("paper_research_ev_inr")
    if raw is None and isinstance(c.get("score_breakdown"), dict):
        raw = c["score_breakdown"].get("paper_research_ev_inr")
    if raw is None or raw == "":
        return None
    try:
        import math

        val = float(raw)
        return val if math.isfinite(val) else None
    except (TypeError, ValueError):
        return None


def _is_paper_research_eligible(c: dict[str, Any], *, active: bool) -> bool:
    """Strictly opt-in PAPER-only eligibility for directional setups blocked solely by risk-neutral EV."""
    if not active:
        return False
    if c.get("status") != "WAIT" or c.get("asset_class") == "FUTURES" or not c.get("legs"):
        return False
    if c.get("capital_feasible") is not True:
        return False
    if str(c.get("direction") or "").upper() not in {"BULLISH", "BEARISH"}:
        return False
    vetos = {str(v).strip() for v in (c.get("veto_reasons") or []) if str(v).strip()}
    if not vetos or not vetos.issubset(_RESEARCH_RELAXABLE_EV_VETOES):
        return False
    if c.get("entry_rule_failures"):
        return False
    research_ev = _extract_paper_research_ev(c)
    return research_ev is not None and research_ev > 0.0


def _select_best_candidate_for_symbol(
    *,
    sym: str,
    sym_cands: list[dict[str, Any]],
    source_name: str,
    ai_ctx: dict[str, Any] | None,
    config: dict[str, Any],
    preferred_codes: list[str] | None = None,
    midday_window_active: bool = False,
    now_ist: datetime | None = None,
    paper_research_mode: bool = False,
) -> tuple[dict[str, Any] | None, float, float, bool, list[dict[str, Any]], float | None]:
    """Filter, fail-closed AI gate, and composite-score candidates for one underlying."""
    min_conf = float(config["min_confidence"])
    min_rr = float(config.get("min_reward_to_risk") or 1.2)
    min_credit_rr = float(config.get("min_credit_reward_to_risk") or 0.30)
    require_ev_positive = bool(config.get("require_ev_positive", True))
    min_liq = float(config.get("min_liquidity_score") or 25.0)
    require_ai = bool(config.get("require_ai_alignment", True))

    # Paper calibration: AI alignment is advisory-not-blocking unless the
    # user explicitly saved require_ai_alignment=True. When a trade is
    # selected despite missing/negative AI, the reason is returned as an
    # AI_ADVISORY action so diagnostics/shadow review can split outcomes.
    ai_advisory_reason: str | None = None
    if not require_ai:
        if ai_ctx is None:
            ai_advisory_reason = "AI analysis unavailable (advisory only in paper)"
        elif ai_ctx.get("data_quality") != "VALID" or ai_ctx.get("is_degraded"):
            ai_advisory_reason = "AI validation degraded/stale (advisory only in paper)"
        elif str(ai_ctx.get("decision") or "WAIT").upper() != "CANDIDATE" or ai_ctx.get(
            "validation_verdict"
        ) in {"REJECT", "INSUFFICIENT_DATA"}:
            ai_advisory_reason = (
                f"AI decision={str(ai_ctx.get('decision') or 'WAIT').upper()} "
                f"verdict={ai_ctx.get('validation_verdict')} (advisory only in paper)"
            )

    skip_events: list[dict[str, Any]] = []
    near_miss_score: float | None = None
    top_code = str(sym_cands[0].get("strategy_code") if sym_cands else "AI_GATE")
    viable_cands = [
        c
        for c in sym_cands
        if c.get("status") == "CANDIDATE"
        and c.get("asset_class") != "FUTURES"
        and bool(c.get("legs"))
        and not c.get("veto_reasons")
        and float(c.get("quality_score") or 0.0) > min_conf
    ]
    has_viable_cand = any(bool(c.get("capital_feasible", True)) for c in viable_cands)

    def _build_non_viable_wait_skip() -> tuple[dict[str, Any], float | None]:
        non_vetoed_cands = [
            c
            for c in sym_cands
            if c.get("status") == "CANDIDATE" and c.get("asset_class") != "FUTURES" and not c.get("veto_reasons")
        ]
        best_raw = max((float(c.get("quality_score") or 0.0) for c in non_vetoed_cands), default=0.0)
        if viable_cands:
            infeasible = viable_cands[0]
            infeasible_score = float(infeasible.get("quality_score") or best_raw)
            return (
                _build_action_entry(
                    instrument=sym,
                    strategy_code=str(infeasible.get("strategy_code") or top_code),
                    source=source_name,
                    score_pct=infeasible_score,
                    status="SKIPPED_RISK_BUDGET",
                    reason=str(infeasible.get("sizing_note") or "Per-lot risk exceeds trade budget"),
                ),
                infeasible_score or None,
            )
        vetoed_high = [
            c
            for c in sym_cands
            if c.get("status") == "CANDIDATE"
            and c.get("asset_class") != "FUTURES"
            and bool(c.get("veto_reasons"))
            and float(c.get("quality_score") or 0.0) > min_conf
        ]
        if vetoed_high:
            v_top = max(vetoed_high, key=lambda c: float(c.get("quality_score") or 0.0))
            v_reasons = ", ".join(str(v) for v in (v_top.get("veto_reasons") or [])[:2])
            return (
                _build_action_entry(
                    instrument=sym,
                    strategy_code=str(v_top.get("strategy_code") or top_code),
                    source=source_name,
                    score_pct=float(v_top.get("quality_score") or 0.0),
                    status="SKIPPED_RULE_VETO",
                    reason=f"Blocked by rule veto ({v_reasons})",
                ),
                None,
            )
        wait_high = [
            c
            for c in sym_cands
            if c.get("asset_class") != "FUTURES" and float(c.get("quality_score") or 0.0) > min_conf
        ]
        if wait_high:
            w_top = max(wait_high, key=lambda c: float(c.get("quality_score") or 0.0))
            w_code = str(w_top.get("strategy_code") or top_code)
            w_score = float(w_top.get("quality_score") or 0.0)
            w_vetos = [str(v) for v in (w_top.get("veto_reasons") or []) if v]
            w_fails = [str(v) for v in (w_top.get("entry_rule_failures") or []) if v]
            if w_top.get("status") == "WAIT_CAPITAL" or w_top.get("capital_feasible") is False:
                return (
                    _build_action_entry(
                        instrument=sym,
                        strategy_code=w_code,
                        source=source_name,
                        score_pct=w_score,
                        status="SKIPPED_RISK_BUDGET",
                        reason=str(
                            w_top.get("sizing_note")
                            or (", ".join(w_vetos[:2]) if w_vetos else "Per-lot risk exceeds trade budget")
                        ),
                    ),
                    w_score or None,
                )
            detail_parts = w_vetos[:2] or w_fails[:2] or [str(w_top.get("status") or "WAIT")]
            return (
                _build_action_entry(
                    instrument=sym,
                    strategy_code=w_code,
                    source=source_name,
                    score_pct=w_score,
                    status="SKIPPED_RULE_VETO",
                    reason=f"Held in {w_top.get('status') or 'WAIT'} ({', '.join(detail_parts)})",
                ),
                w_score or None,
            )
        return (
            _build_action_entry(
                instrument=sym,
                strategy_code=top_code,
                source=source_name,
                score_pct=best_raw,
                status="SKIPPED_CONFIDENCE",
                reason=f"No non-vetoed CANDIDATE above {min_conf:.0f}% threshold",
            ),
            best_raw or None,
        )

    if require_ai:
        if ai_ctx is None:
            if not has_viable_cand:
                wait_skip, wait_near = _build_non_viable_wait_skip()
                skip_events.append(wait_skip)
                return None, 0.0, 0.0, False, skip_events, wait_near
            non_vetoed_cands = [
                c
                for c in sym_cands
                if c.get("status") == "CANDIDATE" and c.get("asset_class") != "FUTURES" and not c.get("veto_reasons")
            ]
            best_raw = max((float(c.get("quality_score") or 0.0) for c in non_vetoed_cands), default=0.0)
            skip_events.append(
                _build_action_entry(
                    instrument=sym,
                    strategy_code=top_code,
                    source=source_name,
                    score_pct=best_raw,
                    status="SKIPPED_AI_REQUIRED",
                    reason="Fail-closed: AI analysis required (require_ai_alignment=True)",
                )
            )
            return None, 0.0, 0.0, False, skip_events, None
        ai_dec = str(ai_ctx.get("decision") or "WAIT").upper()
        ai_conf_val = float(ai_ctx.get("confidence") or 0.0)
        if ai_dec == "REJECT":
            skip_events.append(
                _build_action_entry(
                    instrument=sym,
                    strategy_code=top_code,
                    source=source_name,
                    score_pct=ai_conf_val,
                    status="SKIPPED_AI_VETO",
                    reason=f"Blocked by AI REJECT verdict ({ai_conf_val:.0f}% conf)",
                )
            )
            return None, 0.0, 0.0, False, skip_events, None
        if ai_ctx.get("data_quality") != "VALID" or ai_ctx.get("is_degraded"):
            skip_events.append(
                _build_action_entry(
                    instrument=sym,
                    strategy_code=top_code,
                    source=source_name,
                    score_pct=ai_conf_val,
                    status="SKIPPED_AI_DEGRADED",
                    reason="Fail-closed: AI validation degraded or stale market data",
                )
            )
            return None, 0.0, 0.0, False, skip_events, None
        if ai_dec != "CANDIDATE" or ai_ctx.get("validation_verdict") in {"REJECT", "INSUFFICIENT_DATA"}:
            skip_events.append(
                _build_action_entry(
                    instrument=sym,
                    strategy_code=top_code,
                    source=source_name,
                    score_pct=ai_conf_val,
                    status="SKIPPED_AI_NOT_CANDIDATE",
                    reason=f"AI decision={ai_dec} (only CANDIDATE + APPROVE executes)",
                )
            )
            return None, 0.0, 0.0, False, skip_events, None

    ai_vetoed = {
        c for c in (canonical_strategy_code(x) for x in ((ai_ctx or {}).get("vetoed_strategy_codes") or [])) if c
    }
    merged_preferred: list[str] = []
    for raw_code in [*(preferred_codes or []), *((ai_ctx or {}).get("recommended_codes") or [])]:
        code = canonical_strategy_code(raw_code)
        if code and code not in ai_vetoed and code not in merged_preferred:
            merged_preferred.append(code)

    ordered_cands: list[dict[str, Any]] = []
    if merged_preferred:
        by_code = {canonical_strategy_code(c.get("strategy_code")): c for c in sym_cands}
        for code in merged_preferred:
            if code in by_code:
                ordered_cands.append(by_code[code])
        for c in sym_cands:
            if canonical_strategy_code(c.get("strategy_code")) not in set(merged_preferred):
                ordered_cands.append(c)
    else:
        ordered_cands = list(sym_cands)

    scored_viable: list[tuple[int, float, float, bool, dict[str, Any]]] = []
    ai_veto_skipped: dict[str, Any] | None = None
    budget_skipped: dict[str, Any] | None = None
    bias_skipped: dict[str, Any] | None = None
    ev_skipped: dict[str, Any] | None = None
    rr_skipped: dict[str, Any] | None = None
    liq_skipped: dict[str, Any] | None = None

    for c in ordered_cands:
        is_research_cand = False
        if c.get("status") == "CANDIDATE" and c.get("asset_class") != "FUTURES" and c.get("legs"):
            if c.get("veto_reasons"):
                continue
        elif paper_research_mode and _is_paper_research_eligible(c, active=True):
            is_research_cand = True
            c = {**c, "_paper_research_entry": True}
        else:
            continue
        strat_code = str(c.get("strategy_code") or "SETUP")
        raw_score = float(c.get("quality_score") or 0.0)

        if raw_score <= min_conf:
            near_miss_score = max(near_miss_score or 0.0, raw_score)
            continue

        if require_ai and canonical_strategy_code(strat_code) in ai_vetoed:
            if ai_veto_skipped is None:
                ai_veto_skipped = _build_action_entry(
                    instrument=sym,
                    strategy_code=strat_code,
                    source=source_name,
                    score_pct=raw_score,
                    status="SKIPPED_AI_VETO",
                    reason=f"{strat_code} vetoed by AI validation/strategy review",
                )
            continue

        # Enforce explicit capital feasibility when StrategyEngine provided sizing telemetry
        if c.get("capital_feasible") is False:
            if budget_skipped is None:
                budget_skipped = _build_action_entry(
                    instrument=sym,
                    strategy_code=strat_code,
                    source=source_name,
                    score_pct=raw_score,
                    status="SKIPPED_CAPITAL_BUDGET",
                    reason=str(c.get("sizing_note") or "Exceeds configured per-trade risk/margin budget"),
                )
            continue

        if is_research_cand:
            research_ev_val = _extract_paper_research_ev(c)
            if research_ev_val is None or research_ev_val <= 0.0:
                continue
        elif require_ev_positive and c.get("expected_value_inr") is not None:
            try:
                ev_val = float(c["expected_value_inr"])
                if ev_val <= 0.0:
                    if ev_skipped is None:
                        ev_skipped = _build_action_entry(
                            instrument=sym,
                            strategy_code=strat_code,
                            source=source_name,
                            score_pct=raw_score,
                            status="SKIPPED_NEGATIVE_EV",
                            reason=f"Expected value ₹{ev_val:.2f} <= 0",
                        )
                    continue
            except (TypeError, ValueError):
                pass

        # AI bias alignment check
        cand_dir = str(c.get("direction") or "NEUTRAL").upper()
        has_ai_confluence = False
        confluence_bonus = 0.0
        if ai_ctx is not None:
            ai_dec = str(ai_ctx.get("decision") or "").upper()
            ai_bias = str(ai_ctx.get("bias") or "NEUTRAL").upper()
            if (
                require_ai
                and ai_dec in {"CANDIDATE", "WAIT"}
                and cand_dir in {"BULLISH", "BEARISH"}
                and ai_bias in {"BULLISH", "BEARISH"}
                and cand_dir != ai_bias
            ):
                if bias_skipped is None:
                    bias_skipped = _build_action_entry(
                        instrument=sym,
                        strategy_code=strat_code,
                        source=source_name,
                        score_pct=raw_score,
                        status="SKIPPED_BIAS_CONFLICT",
                        reason=f"Strategy={cand_dir} conflicts with AI bias={ai_bias}",
                    )
                continue
            if ai_dec == "CANDIDATE" and (
                (cand_dir == ai_bias and cand_dir in {"BULLISH", "BEARISH"})
                or (
                    cand_dir == "NEUTRAL"
                    and (ai_ctx.get("market_regime") in {"SIDEWAYS_RANGE", "HIGH_VOLATILITY"} or ai_bias == "NEUTRAL")
                )
            ):
                has_ai_confluence = True
                confluence_bonus = 5.0 if cand_dir == ai_bias else 2.5

        sb = c.get("score_breakdown") or {}
        spec = STRATEGY_BY_CODE.get(strat_code)
        is_credit = (
            strat_code in CREDIT_STRATEGY_CODES
            or (spec is not None and spec.category == "SELLING")
            or (isinstance(sb, dict) and sb.get("category") == "SELLING")
        )
        eff_min_rr = min_credit_rr if is_credit else min_rr

        # Category-aware R:R floor
        rr_val = 1.5
        if c.get("reward_to_risk") is not None:
            try:
                rr_val = float(c["reward_to_risk"])
                if rr_val < eff_min_rr:
                    if rr_skipped is None:
                        rr_skipped = _build_action_entry(
                            instrument=sym,
                            strategy_code=strat_code,
                            source=source_name,
                            score_pct=raw_score,
                            status="SKIPPED_LOW_RR",
                            reason=f"Reward:Risk {rr_val:.2f} < minimum {eff_min_rr:.2f}",
                        )
                    continue
            except (TypeError, ValueError):
                pass

        # Optional liquidity floor when StrategyEngine breakdown is present
        if isinstance(sb, dict) and sb.get("min_leg_liquidity_score") is not None:
            try:
                liq = float(sb["min_leg_liquidity_score"])
                if liq < min_liq:
                    if liq_skipped is None:
                        liq_skipped = _build_action_entry(
                            instrument=sym,
                            strategy_code=strat_code,
                            source=source_name,
                            score_pct=raw_score,
                            status="SKIPPED_LOW_LIQUIDITY",
                            reason=f"Liquidity score {liq:.1f} < minimum {min_liq:.0f}",
                        )
                    continue
            except (TypeError, ValueError):
                pass

        rec_bonus = 0.0
        if has_ai_confluence and merged_preferred:
            if strat_code == merged_preferred[0]:
                rec_bonus = 4.0
            elif strat_code in merged_preferred:
                rec_bonus = 2.0
        rr_bonus = max(0.0, min(3.0, (rr_val - eff_min_rr) * 1.5))
        composite = round(raw_score + confluence_bonus + rec_bonus + rr_bonus, 2)
        midday_ok = (
            0
            if _is_midday_chop_blocked(
                c, midday_window_active=midday_window_active, has_conf=has_ai_confluence, now_ist=now_ist
            )
            else 1
        )
        scored_viable.append((midday_ok, composite, raw_score, has_ai_confluence, c))

    if scored_viable:
        # Auto-Hedge Upgrade Policy: prefer 2+ leg hedged spreads over single-leg naked options
        # whenever IVP >= 60%, India VIX >= 17, or an opposing OI wall is < 0.75% away.
        hedged_codes = {
            "BULL_CALL_SPREAD",
            "BEAR_PUT_SPREAD",
            "SWING_BULL_CALL_SPREAD",
            "SWING_BEAR_PUT_SPREAD",
            "BULL_PUT_SPREAD",
            "BEAR_CALL_SPREAD",
        }
        single_dir_codes = {"LONG_CALL_MOMENTUM", "LONG_PUT_MOMENTUM", "VWAP_CPR_PULLBACK"}
        hedged_dirs: set[str] = set()
        upgrade_dirs: set[str] = set()
        for _mid_ok, _comp, _raw, _conf, cand in scored_viable:
            c_code = str(cand.get("strategy_code") or "")
            c_dir = str(cand.get("direction") or "NEUTRAL").upper()
            sb_map = cand.get("score_breakdown") or {}
            is_hedged = len(cand.get("legs") or []) >= 2 and c_code in hedged_codes
            if is_hedged and c_dir in {"BULLISH", "BEARISH"}:
                hedged_dirs.add(c_dir)
            if c_code in single_dir_codes and (
                cand.get("hedge_upgrade_recommended")
                or (isinstance(sb_map, dict) and sb_map.get("hedge_upgrade_recommended"))
            ):
                upgrade_dirs.add(c_dir)

        active_upgrade_dirs = hedged_dirs & upgrade_dirs
        if active_upgrade_dirs:
            adjusted: list[tuple[int, float, float, bool, dict[str, Any]]] = []
            for mid_ok, comp, raw, conf, cand in scored_viable:
                c_code = str(cand.get("strategy_code") or "")
                c_dir = str(cand.get("direction") or "NEUTRAL").upper()
                new_comp = comp
                c_copy = dict(cand)
                if c_dir in active_upgrade_dirs:
                    if len(c_copy.get("legs") or []) >= 2 and c_code in hedged_codes:
                        new_comp = round(comp + 6.5, 2)
                        sb_copy = dict(c_copy.get("score_breakdown") or {})
                        sb_copy["auto_hedge_upgraded"] = True
                        c_copy["score_breakdown"] = sb_copy
                    elif c_code in single_dir_codes and len(c_copy.get("legs") or []) == 1:
                        new_comp = round(comp - 6.5, 2)
                adjusted.append((mid_ok, new_comp, raw, conf, c_copy))
            scored_viable = adjusted

        scored_viable.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        _mid_ok, top_comp, top_raw, top_conf, top_cand = scored_viable[0]
        advisory_events: list[dict[str, Any]] = []
        top_code = canonical_strategy_code(str(top_cand.get("strategy_code") or ""))
        if not require_ai and top_code in ai_vetoed:
            ai_advisory_reason = f"{top_code} vetoed by AI review (advisory only in paper)"
        if ai_advisory_reason:
            advisory_events.append(
                _build_action_entry(
                    instrument=sym,
                    strategy_code=str(top_cand.get("strategy_code") or top_code),
                    source=source_name,
                    score_pct=top_raw,
                    status="AI_ADVISORY",
                    reason=ai_advisory_reason,
                )
            )
        return top_cand, top_comp, top_raw, top_conf, advisory_events, near_miss_score

    for skip in (bias_skipped, ai_veto_skipped, ev_skipped, budget_skipped, rr_skipped, liq_skipped):
        if skip is not None:
            skip_events.append(skip)
            break
    if not skip_events and sym_cands:
        wait_skip, wait_near = _build_non_viable_wait_skip()
        skip_events.append(wait_skip)
        if near_miss_score is None:
            near_miss_score = wait_near
    return None, 0.0, 0.0, False, skip_events, near_miss_score


async def get_auto_trade_status(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    settings = get_settings()
    config = await get_auto_trade_config(db, user_id)
    state_row = await db.scalar(
        select(UserSetting).where(
            UserSetting.user_id == user_id,
            UserSetting.setting_key == AUTO_TRADE_STATE_KEY,
        )
    )
    state = dict(state_row.setting_value) if (state_row and isinstance(state_row.setting_value, dict)) else {}

    profile = await db.scalar(select(RiskProfile).where(RiskProfile.user_id == user_id))
    acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
    now = utc_now()
    today_ist = to_ist(now).date()
    daily_snap = await db.scalar(
        select(DailyRiskSnapshot).where(
            DailyRiskSnapshot.user_id == user_id,
            DailyRiskSnapshot.trading_date == today_ist,
            DailyRiskSnapshot.execution_mode == "PAPER",
        )
    )
    open_baskets = (
        await count_open_baskets(db, user_id=user_id, execution_mode="PAPER", paper_account_id=acc.id)
        if acc is not None
        else 0
    )
    daily_trades = await _count_today_auto_trades(db, user_id, now)
    cooldowns = (
        await _compute_cooldown_map(db, acc_id=acc.id, cooldown_minutes=int(config["cooldown_minutes"]), now=now)
        if acc is not None
        else {}
    )

    cap_inr = profile.capital_inr if profile else settings.initial_capital_inr
    risk_pct = (
        min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct)
        if profile
        else settings.default_risk_per_trade_pct
    )
    risk_budget_inr = (cap_inr * risk_pct / Decimal("100")).quantize(Decimal("0.01"))
    daily_limit_pct = profile.daily_loss_limit_pct if profile else settings.daily_loss_limit_pct
    daily_limit_inr = (cap_inr * daily_limit_pct / Decimal("100")).quantize(Decimal("0.01"))

    realized_today = daily_snap.realized_pnl_inr if daily_snap else Decimal("0.00")
    open_mtm = Decimal("0.00")
    if acc is not None:
        try:
            overlay = await PaperTradingEngine(get_broker_adapter_safe()).get_open_positions_live_overlay(
                db, user_id, acc=acc
            )
            open_mtm = sum((mtm for _, mtm in overlay.values()), Decimal("0.00")).quantize(Decimal("0.01"))
        except Exception as exc:
            logger.debug("auto_trade_status_live_overlay_fallback", error=str(exc))
    drawdown_used_pct = _compute_drawdown_used_pct(
        realized_today=realized_today,
        open_mtm=open_mtm,
        daily_limit_inr=daily_limit_inr,
    )
    max_sim_pos = profile.max_simultaneous_positions if profile else settings.max_simultaneous_positions
    avail_inr = ((acc.cash_balance_inr - acc.reserved_margin_inr) if acc else cap_inr).quantize(Decimal("0.01"))
    resv_inr = (acc.reserved_margin_inr if acc else Decimal("0.00")).quantize(Decimal("0.01"))

    return {
        "trading_mode": settings.trading_mode.value,
        "live_execution_enabled": settings.live_execution_enabled,
        "broker_adapter": settings.broker_adapter,
        "paper_mode_active": (settings.trading_mode == TradingMode.PAPER and not settings.live_execution_enabled),
        "market_session": get_nse_market_status().to_dict(),
        "config": config,
        "last_run_at": state.get("last_run_at"),
        "last_run_ist": state.get("last_run_ist"),
        "last_summary": state.get("last_summary"),
        "recent_actions": list(state.get("recent_actions") or []),
        "diagnostics": {
            "open_positions": int(open_baskets),
            "max_positions": int(max_sim_pos),
            "daily_auto_trades": daily_trades,
            "max_daily_auto_trades": int(config["max_daily_auto_trades"]),
            "available_funds_inr": str(avail_inr),
            "reserved_margin_inr": str(resv_inr),
            "risk_budget_per_trade_inr": str(risk_budget_inr),
            "drawdown_used_pct": round(drawdown_used_pct, 1),
            "drawdown_pause_pct": float(config["drawdown_pause_pct"]),
            "consecutive_losses": int(daily_snap.consecutive_losses if daily_snap else 0),
            "active_cooldowns": cooldowns,
            "kill_switch_active": bool(profile.kill_switch_active) if profile else False,
        },
    }


def get_broker_adapter_safe() -> BrokerAdapter:
    from app.brokers.factory import get_broker_adapter

    return get_broker_adapter()


async def _shadow_settlement_tick(db: AsyncSession, *, broker: BrokerAdapter, now: datetime) -> None:
    """Settle open shadow-ledger candidates against fresh quotes (best-effort).

    H8: marks are fetched for ALL open candidates (paginated, oldest
    first — matching settlement order) with no symbol cap, and a leg
    without a real bid/ask contributes no mark (no LTP fallback: exits
    priced at LTP understate spread on illiquid legs). Uses batched
    ``MarketDataService._fetch_quotes_map`` (SmartWebSocketV2 cache +
    50-symbol REST batches) and throttles live runs to once per 5 min
    so settlement never starves the 0.9 req/s broker quote bucket.
    """
    try:
        from app.market_data.ingestion.service import MarketDataService
        from app.models.market import Instrument
        from app.models.shadow import ShadowCandidate

        settings = get_settings()
        is_live = getattr(broker, "adapter_name", "mock") == "angel_one" and settings.environment != "test"
        throttle_key = "shadow:settlement:last_run"
        if is_live:
            from app.notifications.scanner import is_scan_in_progress

            if is_scan_in_progress():
                return
            if await shared_cache.get_json(throttle_key) is not None:
                return

        open_rows: list[ShadowCandidate] = []
        page_size = 200
        offset = 0
        while True:
            page = list(
                (
                    await db.scalars(
                        select(ShadowCandidate)
                        .where(ShadowCandidate.status == "OPEN")
                        .order_by(ShadowCandidate.entry_ts.asc(), ShadowCandidate.id.asc())
                        .limit(page_size)
                        .offset(offset)
                    )
                ).all()
            )
            open_rows.extend(page)
            if len(page) < page_size:
                break
            offset += page_size
        if not open_rows:
            return
        if is_live:
            await shared_cache.set_json(throttle_key, {"ts": now.isoformat()}, ttl_seconds=300)

        symbols = sorted(
            {
                str(leg.get("trading_symbol") or "")
                for row in open_rows
                for leg in (row.legs or [])
                if leg.get("trading_symbol")
            }
        )
        underlyings = sorted({row.underlying_name for row in open_rows if row.underlying_name})
        svc = MarketDataService(broker)

        # Resolve all option contracts & spot instruments in bulk SQL queries
        # instead of N+1 get_instrument + single-symbol get_quote calls.
        sym_inst_by_name: dict[str, Instrument] = {}
        for i in range(0, len(symbols), 250):
            chunk = symbols[i : i + 250]
            rows = (
                await db.scalars(
                    select(Instrument).where(
                        Instrument.trading_symbol.in_(chunk),
                        Instrument.is_active.is_(True),
                    )
                )
            ).all()
            for inst in rows:
                sym_inst_by_name[inst.trading_symbol] = inst

        spot_inst_by_und: dict[str, Instrument] = {}
        if underlyings:
            spot_rows = (
                await db.scalars(
                    select(Instrument).where(
                        Instrument.underlying_name.in_(underlyings),
                        Instrument.instrument_type.in_(["INDEX", "EQ"]),
                        Instrument.is_active.is_(True),
                    )
                )
            ).all()
            for inst in spot_rows:
                spot_inst_by_und.setdefault(inst.underlying_name, inst)

        all_insts = list(
            {(i.exchange, i.token): i for i in [*sym_inst_by_name.values(), *spot_inst_by_und.values()]}.values()
        )
        if not all_insts:
            return
        qmap_coro = svc._fetch_quotes_map(all_insts)
        quote_map = await (asyncio.wait_for(qmap_coro, timeout=45.0) if is_live else qmap_coro)

        marks: dict[str, tuple[Decimal, Decimal]] = {}
        for sym, inst in sym_inst_by_name.items():
            quote = quote_map.get((inst.exchange, inst.token))
            if quote is None:
                continue
            bid = quote.bid_price
            ask = quote.ask_price
            if bid and ask and bid > Decimal("0") and ask >= bid:
                marks[sym] = (bid, ask)

        spots: dict[str, Decimal] = {}
        for und, inst in spot_inst_by_und.items():
            quote = quote_map.get((inst.exchange, inst.token))
            if quote is not None and quote.ltp and quote.ltp > Decimal("0"):
                spots[und] = quote.ltp

        if marks or spots:
            await shadow_settle_due(db, marks_by_symbol=marks, spot_by_underlying=spots, now_utc=now)
    except Exception:
        logger.warning("shadow_settlement_tick_failed", exc_info=True)


async def maybe_auto_trade_for_user(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user: User | None = None,
    user_id: uuid.UUID | None = None,
    candidates_by_symbol: dict[str, list[dict[str, Any]]] | None = None,
    ai_results: list[dict[str, Any]] | None = None,
    trigger_source: str = "SCAN",
) -> dict[str, Any]:
    """Execute qualified, AI-aligned >min_confidence% CANDIDATE signals with risk-scaled sizing & lifecycle exits."""
    uid = user_id if user_id is not None else (user.id if user is not None else None)
    if uid is None:
        raise ValueError("user or user_id is required")
    async with _get_user_auto_lock(uid):
        return await _maybe_auto_trade_for_user_locked(
            db,
            broker=broker,
            uid=uid,
            candidates_by_symbol=candidates_by_symbol,
            ai_results=ai_results,
            trigger_source=trigger_source,
        )


async def _record_shadow_candidates_best_effort(
    db: AsyncSession,
    *,
    uid: uuid.UUID,
    candidates_by_symbol: dict[str, list[dict[str, Any]]] | None,
    ai_results: list[dict[str, Any]] | None = None,
    ai_map: dict[str, dict[str, Any]] | None = None,
    profile: Any | None = None,
) -> None:
    """Record scanner candidates to the shadow ledger (best-effort analytics).

    Runs even when auto-trade is disabled: shadow evidence is what clears
    the scalp/0DTE shadow gate, so gating recording on auto-trade being
    enabled starved the ledger exactly while the gate was unproven.
    ``record_generated_candidates`` dedupes on candidate_ref and on the
    same-day setup signature, so repeated 3-minute scans update the OPEN
    row instead of inserting duplicates.
    """
    try:
        strat_map = {k.upper(): list(v) for k, v in (candidates_by_symbol or {}).items()}
        all_records = [rec for recs in strat_map.values() for rec in recs]
        if not all_records:
            return
        eff_profile = profile if profile is not None else await get_or_create_risk_profile(db, uid)
        eff_ai_map = (
            ai_map if ai_map is not None else await _load_recent_ai_map(db, ai_results=ai_results, now=utc_now())
        )
        regime_by_symbol = {
            sym: str((eff_ai_map.get(sym) or {}).get("market_regime") or "UNKNOWN") for sym in strat_map
        }
        await shadow_record_candidates(
            db,
            all_records,
            source="PAPER",
            user_id=uid,
            capital_inr=eff_profile.capital_inr,
            risk_pct=min(eff_profile.risk_per_trade_pct, eff_profile.max_risk_per_trade_pct),
            regime_by_symbol=regime_by_symbol,
        )
    except Exception:
        logger.warning("shadow_record_candidates_failed", exc_info=True)


async def _maybe_auto_trade_for_user_locked(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    uid: uuid.UUID,
    candidates_by_symbol: dict[str, list[dict[str, Any]]] | None = None,
    ai_results: list[dict[str, Any]] | None = None,
    trigger_source: str = "SCAN",
) -> dict[str, Any]:
    config = await get_auto_trade_config(db, uid)
    if not config.get("enabled"):
        # Shadow evidence must accumulate while auto-trade is off (it is
        # what clears the scalp/0DTE shadow gate), and the disabled state
        # must be visible in diagnostics instead of indistinguishable from
        # a dead scanner. Persist like every other early-return summary.
        # Settlement marks only while the market session is active (same
        # guard as the enabled path) so stale off-hours quotes cannot
        # settle counterfactuals; recording itself is always safe.
        if get_settings().environment == "test" or get_nse_market_status().scanner_active:
            await _shadow_settlement_tick(db, broker=broker, now=utc_now())
        await _record_shadow_candidates_best_effort(
            db,
            uid=uid,
            candidates_by_symbol=candidates_by_symbol,
            ai_results=ai_results,
        )
        action = _build_action_entry(
            instrument="SYSTEM",
            strategy_code="AUTO_PAPER",
            source=trigger_source,
            score_pct=0.0,
            status="SKIPPED_DISABLED",
            reason="Auto-trade disabled",
        )
        await _persist_auto_trade_state(db, uid, [action], summary="Auto-trade disabled")
        await db.commit()
        return {"enabled": False, "executed": [], "skipped": [action], "summary": "Auto-trade disabled"}

    settings = get_settings()
    min_conf = float(config["min_confidence"])
    new_actions: list[dict[str, Any]] = []
    executed: list[dict[str, Any]] = []
    executed_candidate_refs: list[str] = []
    executed_journal_linkage: dict[str, str] = {}
    skipped: list[dict[str, Any]] = []

    if settings.trading_mode != TradingMode.PAPER or settings.live_execution_enabled:
        action = _build_action_entry(
            instrument="SYSTEM",
            strategy_code="AUTO_PAPER",
            source=trigger_source,
            score_pct=0.0,
            status="SKIPPED_MODE",
            reason=f"Requires PAPER mode (active={settings.trading_mode.value})",
        )
        skipped.append(action)
        await _persist_auto_trade_state(db, uid, [action], summary="Skipped: Paper mode not active")
        async with acquire_sqlite_write_lock(db):
            await db.commit()
        return {"enabled": True, "executed": [], "skipped": skipped}

    now = utc_now()
    mkt_status = get_nse_market_status(now)
    if settings.environment != "test" and not mkt_status.scanner_active:
        action = _build_action_entry(
            instrument="SYSTEM",
            strategy_code="MARKET_HOURS",
            source=trigger_source,
            score_pct=0.0,
            status="SKIPPED_MARKET_CLOSED",
            reason=f"{mkt_status.reason} — automated entries paused until {mkt_status.next_open_ist}",
        )
        skipped.append(action)
        await _persist_auto_trade_state(db, uid, [action], summary=f"Paused: {mkt_status.reason}")
        async with acquire_sqlite_write_lock(db):
            await db.commit()
        return {"enabled": True, "executed": [], "skipped": skipped, "market_session": mkt_status.to_dict()}

    # Step 1: Close expired time-stop / AI-reversed auto positions BEFORE evaluating new entries
    lifecycle_closed = await manage_open_auto_positions(
        db,
        broker=broker,
        user_id=uid,
        ai_results=ai_results,
        trigger_source=trigger_source,
        now_override_utc=now,
    )

    # S2 shadow ledger: settle open counterfactual candidates against fresh
    # marks (best-effort analytics; never blocks the trade path).
    await _shadow_settlement_tick(db, broker=broker, now=now)

    profile = await get_or_create_risk_profile(db, uid)
    profile_capital_inr = profile.capital_inr
    profile_risk_pct = min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct)
    profile_daily_loss_limit_pct = profile.daily_loss_limit_pct
    profile_max_exposure_pct = profile.max_open_exposure_pct
    profile_max_simultaneous_positions = int(profile.max_simultaneous_positions)
    if profile.kill_switch_active:
        action = _build_action_entry(
            instrument="SYSTEM",
            strategy_code="AUTO_PAPER",
            source=trigger_source,
            score_pct=0.0,
            status="SKIPPED_KILL_SWITCH",
            reason="Global kill switch is active",
        )
        skipped.append(action)
        await _persist_auto_trade_state(db, uid, [action], summary="Blocked: Kill switch active")
        async with acquire_sqlite_write_lock(db):
            await db.commit()
        return {"enabled": True, "executed": [], "skipped": skipped, "lifecycle_closed": lifecycle_closed}

    event_active, blocking = await is_event_risk_active(db)
    if event_active:
        titles = ", ".join(b.get("title", "Macro Event") for b in blocking[:2])
        action = _build_action_entry(
            instrument="SYSTEM",
            strategy_code="AUTO_PAPER",
            source=trigger_source,
            score_pct=0.0,
            status="SKIPPED_EVENT_RISK",
            reason=f"Blocking macro/news event active ({titles})",
        )
        skipped.append(action)
        await _persist_auto_trade_state(db, uid, [action], summary=action["reason"])
        async with acquire_sqlite_write_lock(db):
            await db.commit()
        return {"enabled": True, "executed": [], "skipped": skipped, "lifecycle_closed": lifecycle_closed}

    now_ist = to_ist(now)
    # Scheduled scanner avoids opening volatility spike (09:15-09:20) and late intraday entries (>=14:00)
    if (
        config.get("avoid_opening_closing_window")
        and settings.environment != "test"
        and trigger_source != "MANUAL"
        and now_ist.weekday() < 5
    ):
        t_ist = now_ist.time()
        in_open_spike = time(9, 15) <= t_ist < time(9, 20)
        holding_sel = str(config.get("holding_mode") or "INTRADAY")
        in_late_cutoff = holding_sel == "INTRADAY" and time(14, 0) <= t_ist <= NSE_MARKET_CLOSE
        if in_open_spike or in_late_cutoff:
            window_reason = (
                "Skipped opening spike window (09:15-09:20 IST)"
                if in_open_spike
                else "Skipped late INTRADAY entry window (>=14:00 IST)"
            )
            action = _build_action_entry(
                instrument="SYSTEM",
                strategy_code="SESSION_GUARD",
                source=trigger_source,
                score_pct=0.0,
                status="SKIPPED_SESSION_WINDOW",
                reason=window_reason,
            )
            skipped.append(action)
            await _persist_auto_trade_state(db, uid, [action], summary=window_reason)
            async with acquire_sqlite_write_lock(db):
                await db.commit()
            return {"enabled": True, "executed": [], "skipped": skipped, "lifecycle_closed": lifecycle_closed}

    await apply_due_risk_limit_updates(db, profile, today_ist=now_ist.date())
    paper_engine = PaperTradingEngine(broker)
    acc = await paper_engine.get_or_create_account(db, uid)
    live_state = await compute_live_risk_state(
        db,
        broker=broker,
        user_id=uid,
        execution_mode="PAPER",
        profile=profile,
    )
    dd_ladder = compute_drawdown_ladder_state(
        current_equity_inr=live_state.broker_equity_inr,
        peak_equity_inr=profile.peak_equity_inr,
        peak_drawdown_halved=profile.peak_drawdown_halved,
        daily_pnl_inr=live_state.today_realized_pnl_inr + live_state.today_unrealized_pnl_inr,
        weekly_pnl_inr=live_state.weekly_realized_pnl_inr + live_state.today_unrealized_pnl_inr,
    )
    dd_peak_equity_inr = dd_ladder["peak_equity_inr"]
    dd_peak_drawdown_halved = bool(dd_ladder["peak_drawdown_halved"])
    if dd_ladder["trading_halted"]:
        profile.peak_equity_inr = dd_peak_equity_inr
        profile.peak_drawdown_halved = dd_peak_drawdown_halved
        halt_msg = "; ".join(dd_ladder["reasons"])
        action = _build_action_entry(
            instrument="SYSTEM",
            strategy_code="DRAWDOWN_LADDER",
            source=trigger_source,
            score_pct=0.0,
            status="SKIPPED_DRAWDOWN_GUARD",
            reason=f"Drawdown ladder halted entries: {halt_msg}",
        )
        skipped.append(action)
        await _persist_auto_trade_state(db, uid, [action], summary=action["reason"])
        async with acquire_sqlite_write_lock(db):
            await db.commit()
        return {"enabled": True, "executed": [], "skipped": skipped, "lifecycle_closed": lifecycle_closed}
    open_positions = list(
        (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
    )
    open_underlyings = {(p.underlying_name or "").upper() for p in open_positions if p.underlying_name}
    open_baskets = await count_open_baskets(db, user_id=uid, execution_mode="PAPER", paper_account_id=acc.id)

    today_ist = now_ist.date()
    daily_snap = await db.scalar(
        select(DailyRiskSnapshot).where(
            DailyRiskSnapshot.user_id == uid,
            DailyRiskSnapshot.trading_date == today_ist,
            DailyRiskSnapshot.execution_mode == "PAPER",
        )
    )
    daily_limit_inr = (profile_capital_inr * profile_daily_loss_limit_pct / Decimal("100")).quantize(Decimal("0.01"))
    realized_today = daily_snap.realized_pnl_inr if daily_snap else Decimal("0.00")
    live_overlay = await paper_engine.get_open_positions_live_overlay(db, uid, acc=acc, positions=open_positions)
    unrealized_today = sum((mtm for _, mtm in live_overlay.values()), Decimal("0.00"))
    drawdown_used_pct = _compute_drawdown_used_pct(
        realized_today=realized_today,
        open_mtm=unrealized_today,
        daily_limit_inr=daily_limit_inr,
    )
    drawdown_cap = float(config.get("drawdown_pause_pct") or 60.0)
    if drawdown_used_pct >= drawdown_cap:
        action = _build_action_entry(
            instrument="SYSTEM",
            strategy_code="DRAWDOWN_GUARD",
            source=trigger_source,
            score_pct=round(drawdown_used_pct, 1),
            status="SKIPPED_DRAWDOWN_GUARD",
            reason=f"Daily loss reached {drawdown_used_pct:.1f}% >= {drawdown_cap:.0f}% auto-pause limit",
        )
        skipped.append(action)
        await _persist_auto_trade_state(db, uid, [action], summary=action["reason"])
        async with acquire_sqlite_write_lock(db):
            await db.commit()
        return {"enabled": True, "executed": [], "skipped": skipped, "lifecycle_closed": lifecycle_closed}

    daily_auto_trades = await _count_today_auto_trades(db, uid, now)
    max_daily_trades = int(config.get("max_daily_auto_trades") or 4)
    if daily_auto_trades >= max_daily_trades:
        action = _build_action_entry(
            instrument="SYSTEM",
            strategy_code="DAILY_CAP",
            source=trigger_source,
            score_pct=0.0,
            status="SKIPPED_DAILY_CAP",
            reason=f"Daily auto-trade limit reached ({daily_auto_trades}/{max_daily_trades})",
        )
        skipped.append(action)
        await _persist_auto_trade_state(db, uid, [action], summary=action["reason"])
        async with acquire_sqlite_write_lock(db):
            await db.commit()
        return {"enabled": True, "executed": [], "skipped": skipped, "lifecycle_closed": lifecycle_closed}

    cooldown_map = await _compute_cooldown_map(
        db, acc_id=acc.id, cooldown_minutes=int(config.get("cooldown_minutes") or 0), now=now
    )

    strat_map = {k.upper(): list(v) for k, v in (candidates_by_symbol or {}).items()}
    ai_map = await _load_recent_ai_map(db, ai_results=ai_results, now=now)
    notifier = NotificationService()
    trades_left = int(config["max_trades_per_scan"])
    holding_default = str(config["holding_mode"] or "INTRADAY")
    trailing_sl_pct = Decimal(str(config.get("trailing_sl_pct") or 15.0)).quantize(Decimal("0.01"))
    consecutive_losses = int(daily_snap.consecutive_losses if daily_snap else 0)

    # Collect prioritized signal candidates:
    # (priority_rank, composite_score, raw_score_pct, has_ai_confluence, source, symbol, candidate_dict)
    queue: list[tuple[int, float, float, bool, str, str, dict[str, Any]]] = []
    near_misses: list[tuple[float, str, str]] = []
    pre_filtered_symbols: set[str] = set()

    midday_window_active = (
        bool(config.get("avoid_midday_chop_ist"))
        and settings.environment != "test"
        and trigger_source != "MANUAL"
        and now_ist.weekday() < 5
        and time(11, 45) <= now_ist.time() < time(13, 15)
    )

    paper_research_active = (
        bool(config.get("paper_research_mode", False))
        and settings.trading_mode == TradingMode.PAPER
    )
    if config["allow_ai_signals"]:
        for item in ai_results or []:
            analysis = item.get("analysis") or {}
            sym = str(analysis.get("instrument") or "").upper()
            if not sym:
                continue
            decision = str(analysis.get("decision") or "WAIT").upper()
            conf = float(analysis.get("confidence") or 0.0)
            opp = item.get("opportunity") or {}
            strat_code = str(opp.get("strategy_code") or "AI_SETUP")
            if conf <= min_conf:
                near_misses.append((conf, sym, f"AI {decision}"))
                continue
            if decision != "CANDIDATE":
                skipped_act = _build_action_entry(
                    instrument=sym,
                    strategy_code=strat_code,
                    source="AI_ANALYSIS",
                    score_pct=conf,
                    status="SKIPPED_VALIDATION",
                    reason=f"AI decision is {decision} (only CANDIDATE executes)",
                )
                skipped.append(skipped_act)
                new_actions.append(skipped_act)
                pre_filtered_symbols.add(sym)
                continue

            sym_cands = strat_map.get(sym, [])
            ai_pref_codes = list((ai_map.get(sym) or {}).get("recommended_codes") or [])
            chosen, comp_score, raw_score, has_conf, cand_skips, _ = _select_best_candidate_for_symbol(
                sym=sym,
                sym_cands=sym_cands,
                source_name="AI_ANALYSIS",
                ai_ctx=ai_map.get(sym),
                config=config,
                preferred_codes=ai_pref_codes,
                midday_window_active=midday_window_active,
                now_ist=now_ist,
            )
            if chosen is None:
                if cand_skips:
                    skipped.extend(cand_skips)
                    new_actions.extend(cand_skips)
                    pre_filtered_symbols.add(sym)
                else:
                    skipped_act = _build_action_entry(
                        instrument=sym,
                        strategy_code=strat_code,
                        source="AI_ANALYSIS",
                        score_pct=conf,
                        status="SKIPPED_NO_LEGS",
                        reason="No defined-risk option/equity legs available for AI CANDIDATE",
                    )
                    skipped.append(skipped_act)
                    new_actions.append(skipped_act)
                continue
            if cand_skips:
                new_actions.extend(cand_skips)
            queue.append((2, comp_score + 2.0, raw_score, True, "AI_ANALYSIS", sym, chosen))

    if config["allow_strategy_signals"]:
        for sym, sym_cands in strat_map.items():
            ai_ctx_sym = ai_map.get(sym)
            chosen, comp_score, raw_score, has_conf, cand_skips, sym_near = _select_best_candidate_for_symbol(
                sym=sym,
                sym_cands=sym_cands,
                source_name="STRATEGY_ENGINE",
                ai_ctx=ai_ctx_sym,
                config=config,
                preferred_codes=list((ai_ctx_sym or {}).get("recommended_codes") or []),
                midday_window_active=midday_window_active,
                now_ist=now_ist,
                paper_research_mode=paper_research_active,
            )
            if sym_near is not None:
                near_misses.append((sym_near, sym, "STRATEGY_ENGINE"))
            if chosen is None:
                if cand_skips and sym not in pre_filtered_symbols:
                    skipped.extend(cand_skips)
                    new_actions.extend(cand_skips)
                continue
            if cand_skips:
                new_actions.extend(cand_skips)
            src_label = "AI+STRATEGY" if has_conf else "STRATEGY_ENGINE"
            queue.append((1, comp_score, raw_score, has_conf, src_label, sym, chosen))

    queue.sort(key=lambda item: (item[1], item[0], item[2]), reverse=True)
    processed_symbols: set[str] = set()
    max_exposure_inr = (profile_capital_inr * profile_max_exposure_pct / Decimal("100")).quantize(Decimal("0.01"))
    pulse_ctx: dict[str, Any] = {}
    corr_matrix: dict[str, dict[str, float]] = {}
    strategy_perf_by_code: dict[str, dict[str, Any]] = {}
    overall_sample_count = 0
    if queue:
        try:
            pulse_ctx = await get_market_pulse(db, broker)
            corr_matrix = await get_correlation_matrix_safe(db, broker)
        except Exception as exc:
            logger.debug("auto_trader_portfolio_context_fallback", error=str(exc))
        try:
            sb_perf = await compute_learning_scoreboard(db, lookback_days=45)
            overall_sample_count = int(sb_perf.get("sample_trades") or 0)
            strategy_perf_by_code = {str(r["strategy_code"]): r for r in (sb_perf.get("strategies") or [])}
        except Exception:
            strategy_perf_by_code = {}

    for _prio, comp_score, score_pct, has_conf, source_name, sym, cand in queue:
        strat_code = str(cand.get("strategy_code") or "AUTO_PAPER")
        if sym in processed_symbols:
            continue
        if _is_midday_chop_blocked(
            cand,
            midday_window_active=midday_window_active,
            has_conf=has_conf,
            now_ist=now_ist,
        ):
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status="SKIPPED_MIDDAY_CHOP",
                reason="Skipped directional entry during midday chop window (11:45-13:15 IST)",
            )
            skipped.append(act)
            new_actions.append(act)
            processed_symbols.add(sym)
            continue
        if sym in open_underlyings:
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status="SKIPPED_DUPLICATE",
                reason=f"Open PaperPosition already exists on {sym}",
            )
            skipped.append(act)
            new_actions.append(act)
            processed_symbols.add(sym)
            continue

        if sym in cooldown_map:
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status="SKIPPED_COOLDOWN",
                reason=f"{sym} in {cooldown_map[sym]}m post-exit cooldown",
            )
            skipped.append(act)
            new_actions.append(act)
            processed_symbols.add(sym)
            continue

        if daily_auto_trades >= max_daily_trades:
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status="SKIPPED_DAILY_CAP",
                reason=f"Daily auto-trade limit reached ({daily_auto_trades}/{max_daily_trades})",
            )
            skipped.append(act)
            new_actions.append(act)
            processed_symbols.add(sym)
            continue

        if open_baskets >= profile_max_simultaneous_positions or trades_left <= 0:
            cap_msg = (
                f"Max simultaneous positions/scan cap reached ({open_baskets}/{profile_max_simultaneous_positions})"
            )
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status="SKIPPED_POSITION_CAP",
                reason=cap_msg,
            )
            skipped.append(act)
            new_actions.append(act)
            processed_symbols.add(sym)
            continue

        cand_legs = list(cand.get("legs") or [])
        cand_exp_raw = cand_legs[0].get("expiry_date") if cand_legs else None
        cand_dte: int | None = None
        if cand_exp_raw:
            try:
                from datetime import date as _date

                cand_exp_dt = _date.fromisoformat(str(cand_exp_raw)[:10])
                cand_dte = max(0, (cand_exp_dt - now_ist.date()).days)
            except ValueError:
                cand_dte = None

        if cand_dte == 0 and now_ist.time() > NSE_0DTE_ENTRY_CUTOFF:
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status="SKIPPED_0DTE_CUTOFF",
                reason="Blocked 0DTE entry after 13:30 IST cutoff",
            )
            skipped.append(act)
            new_actions.append(act)
            processed_symbols.add(sym)
            continue

        cand_short_vol = is_short_vol_strategy(strategy_code=strat_code)
        cand_sleeve = classify_strategy_sleeve(
            strategy_code=strat_code,
            trading_style=str(cand.get("trading_style") or "INTRADAY"),
            dte_days=cand_dte,
            is_short_vol=cand_short_vol,
        )
        sv_blackout, sv_events = await evaluate_short_vol_event_blackout(
            db,
            as_of_utc=now,
            underlying_name=sym,
            is_short_vol=cand_short_vol,
            is_explicit_event_structure=(strat_code == "LOW_IV_BB_SQUEEZE_STRADDLE"),
        )
        if sv_blackout:
            ev_names = ", ".join(e["title"] for e in sv_events[:2])
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status="SKIPPED_EVENT_BLACKOUT",
                reason=f"Short-vol blocked within 2 days of macro event: {ev_names}",
            )
            skipped.append(act)
            new_actions.append(act)
            processed_symbols.add(sym)
            continue

        is_research_trade = bool(cand.get("_paper_research_entry")) and paper_research_active
        source_tag = f"{source_name}:PAPER_RESEARCH" if is_research_trade else source_name
        per_lot_loss_dec = Decimal(str(cand.get("max_loss_per_lot_inr") or "0"))
        if is_research_trade:
            research_ev_num = _extract_paper_research_ev(cand)
            if research_ev_num is None or research_ev_num <= 0.0:
                act = _build_action_entry(
                    instrument=sym,
                    strategy_code=strat_code,
                    source=source_tag,
                    score_pct=score_pct,
                    status="SKIPPED_LOW_EXPECTANCY",
                    reason="PAPER_RESEARCH drift EV unavailable or <= 0",
                )
                skipped.append(act)
                new_actions.append(act)
                processed_symbols.add(sym)
                continue
        elif per_lot_loss_dec > Decimal("0") and cand.get("expected_value_inr") is not None:
            m_stats = await compute_strategy_expectancy_stats(db, strategy_code=strat_code)
            has_hist_ev = m_stats.net_expectancy_inr is not None and (
                m_stats.sample_count >= 10 or m_stats.backtest_expectancy_inr is not None
            )
            eff_ev = m_stats.net_expectancy_inr if has_hist_ev else Decimal(str(cand["expected_value_inr"]))
            # Paper-only calibration: EV > 0 after costs. This loop is
            # unreachable outside PAPER with live execution disabled (mode
            # guard above), and resolve_ev_hurdle_ratio re-checks both, so
            # the live 15% hurdle can never be lowered here by omission.
            paper_ev_ratio, paper_ev_mode = resolve_ev_hurdle_ratio(
                execution_mode="PAPER", settings=settings
            )
            ev_ok, ev_hurdle, _, ev_detail = evaluate_net_expectancy_hurdle(
                expected_value_inr=eff_ev,
                max_loss_inr=per_lot_loss_dec,
                min_ratio=paper_ev_ratio,
            )
            if paper_ev_mode == "PAPER_EV_POSITIVE" and eff_ev <= Decimal("0"):
                ev_ok = False
            if not ev_ok:
                act = _build_action_entry(
                    instrument=sym,
                    strategy_code=strat_code,
                    source=source_name,
                    score_pct=score_pct,
                    status="SKIPPED_LOW_EXPECTANCY",
                    reason=f"Blocked below paper EV>0 hurdle ({ev_detail})",
                )
                skipped.append(act)
                new_actions.append(act)
                processed_symbols.add(sym)
                continue

        processed_symbols.add(sym)
        cand_ng = cand.get("net_greeks") or {}
        est_open_delta = live_state.net_delta
        guard_res = evaluate_portfolio_entry_guard(
            open_positions=open_positions,
            candidate_underlying=sym,
            candidate_direction=str(cand.get("direction") or "NEUTRAL"),
            correlation_matrix=corr_matrix,
            max_correlated_positions=int(config.get("max_correlated_positions") or 1),
            current_portfolio_delta=est_open_delta,
            candidate_net_delta=float(cand_ng.get("net_delta") or 0.0),
        )
        if not guard_res.get("allowed", True):
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status=str(guard_res.get("code") or "SKIPPED_CORRELATION_CAP"),
                reason=str(guard_res.get("reason") or "Blocked by portfolio correlation/delta guard"),
            )
            skipped.append(act)
            new_actions.append(act)
            continue

        cand_style = str(cand.get("trading_style") or "").upper()
        eff_holding = "SWING" if (cand_style == "SWING" or holding_default == "SWING") else "INTRADAY"
        available_funds = (acc.cash_balance_inr - acc.reserved_margin_inr).quantize(Decimal("0.01"))
        remaining_exposure = max(Decimal("0.00"), max_exposure_inr - acc.reserved_margin_inr)
        target_lots = _compute_target_lots(
            config=config,
            profile=profile,
            candidate=cand,
            composite_score=comp_score,
            has_ai_confluence=has_conf,
            available_funds_inr=available_funds,
            remaining_exposure_inr=remaining_exposure,
            consecutive_losses=consecutive_losses,
            drawdown_used_pct=drawdown_used_pct,
        )
        if dd_ladder["size_multiplier"] < Decimal("1.00"):
            target_lots = max(1, int(Decimal(target_lots) * dd_ladder["size_multiplier"]))
        if config.get("enable_vix_kelly_sizing"):
            rr_val = float(cand["reward_to_risk"]) if cand.get("reward_to_risk") else None
            per_lot_l = Decimal(str(cand["max_loss_per_lot_inr"])) if cand.get("max_loss_per_lot_inr") else None
            st_stats = strategy_perf_by_code.get(strat_code) or {}
            eff_win_rate = float(st_stats["win_rate_pct"]) if st_stats.get("win_rate_pct") is not None else None
            eff_samples = int(st_stats.get("trades") or overall_sample_count)
            dyn_sz = calculate_kelly_and_vix_adjusted_lots(
                base_lots=target_lots,
                win_rate_pct=eff_win_rate,
                reward_to_risk=rr_val,
                sample_count=eff_samples,
                vix_level=pulse_ctx.get("vix_level"),
                vix_change_pct=pulse_ctx.get("vix_change_pct"),
                capital_inr=live_state.broker_equity_inr,
                per_lot_loss_inr=per_lot_l,
            )
            target_lots = int(dyn_sz["adjusted_lots"])
            if target_lots <= 0:
                act = _build_action_entry(
                    instrument=sym,
                    strategy_code=strat_code,
                    source=source_tag,
                    score_pct=score_pct,
                    status="SKIPPED_NON_POSITIVE_KELLY",
                    reason="Fractional Kelly <= 0: no trade permitted",
                )
                skipped.append(act)
                new_actions.append(act)
                continue
        if is_research_trade:
            # Strict 1-lot cap for opt-in PAPER_RESEARCH directional exploration trades.
            target_lots = 1

        proj_risk_inr = (per_lot_loss_dec * Decimal(target_lots)).quantize(Decimal("0.01"))
        heat_chk = compute_portfolio_heat_summary(
            live_state.open_risk_items,
            broker_equity_inr=live_state.broker_equity_inr,
            correlation_matrix=corr_matrix,
            candidate_item={
                "basket_id": None,
                "underlying_name": sym,
                "risk_inr": str(proj_risk_inr),
                "sleeve": cand_sleeve,
                "is_short_vol": cand_short_vol,
                "is_zero_dte": bool(cand_dte == 0),
            },
        )
        sleeve_ok = bool((heat_chk["sleeves"].get(cand_sleeve) or {}).get("within_budget", True))
        stress_chk = evaluate_portfolio_stress_panel(
            net_delta=live_state.net_delta + float(cand_ng.get("net_delta") or 0.0) * target_lots,
            net_gamma=live_state.net_gamma + float(cand_ng.get("net_gamma") or 0.0) * target_lots,
            net_vega=live_state.net_vega + float(cand_ng.get("net_vega") or 0.0) * target_lots,
            net_theta_per_day=live_state.net_theta + float(cand_ng.get("net_theta") or 0.0) * target_lots,
            spot_ref_price=live_state.spot_ref_price,
            open_risk_at_sl_inr=float(live_state.open_remaining_max_loss_inr + proj_risk_inr),
            broker_equity_inr=live_state.broker_equity_inr,
        )
        if (
            not heat_chk["within_heat_limit"]
            or not sleeve_ok
            or (cand_dte == 0 and not heat_chk["within_zero_dte_budget"])
            or not stress_chk["passed"]
        ):
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status="SKIPPED_PORTFOLIO_HEAT_OR_STRESS",
                reason=(
                    f"Heat={heat_chk['projected_heat_pct']}%/{heat_chk['heat_limit_pct']}%, "
                    f"sleeve={cand_sleeve}({sleeve_ok}), breaches={','.join(stress_chk['breaches']) or 'NONE'}"
                ),
            )
            skipped.append(act)
            new_actions.append(act)
            continue

        try:
            exec_res = await _execute_candidate_paper(
                db,
                paper_engine=paper_engine,
                user_id=uid,
                candidate=cand,
                holding_mode=eff_holding,
                lots=target_lots,
                trailing_sl_pct=trailing_sl_pct,
            )
            trades_left -= 1
            daily_auto_trades += 1
            open_baskets += 1
            open_underlyings.add(sym)
            # Refresh in-memory open_positions slice for subsequent same-scan correlation checks
            opened_pos_id: str | None = None
            if exec_res.get("basket_id"):
                new_pos_rows = (
                    await db.scalars(
                        select(PaperPosition).where(
                            PaperPosition.paper_account_id == acc.id,
                            PaperPosition.basket_id == uuid.UUID(str(exec_res["basket_id"])),
                        )
                    )
                ).all()
                open_positions.extend(new_pos_rows)
            elif exec_res.get("order_id"):
                new_pos_rows = (
                    await db.scalars(
                        select(PaperPosition).where(
                            PaperPosition.paper_account_id == acc.id,
                            PaperPosition.underlying_name == sym,
                            PaperPosition.status == "OPEN",
                        )
                    )
                ).all()
                existing_ids = {p.id for p in open_positions}
                newly_opened = [p for p in new_pos_rows if p.id not in existing_ids]
                open_positions.extend(newly_opened)
                if newly_opened:
                    opened_pos_id = str(newly_opened[0].id)

            fill_detail = (
                f"Basket {len(exec_res.get('legs') or [])} legs ({target_lots}L)"
                if exec_res.get("basket_id")
                else f"{exec_res.get('trading_symbol')} × {target_lots}L @ ₹{exec_res.get('average_fill_price') or '-'}"
            )
            research_prefix = "[PAPER_RESEARCH] " if is_research_trade else ""
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_tag,
                score_pct=score_pct,
                status="EXECUTED",
                reason=f"{research_prefix}Filled in Paper ({eff_holding}, edge={comp_score:.1f}): {fill_detail}",
            )
            if is_research_trade:
                act["paper_research"] = True
            executed.append({**act, "execution": exec_res, "lots": target_lots, "composite_score": comp_score})
            # Exclude PAPER_RESEARCH trades from shadow-proof / live promotion linkage.
            if cand.get("candidate_id") and not is_research_trade:
                executed_candidate_refs.append(str(cand["candidate_id"]))
                # H4: record candidate -> basket linkage so shadow
                # validation can join TradeJournal realized PnL.
                _linkage_id = exec_res.get("basket_id") or exec_res.get("order_id")
                if _linkage_id:
                    executed_journal_linkage[str(cand["candidate_id"])] = str(_linkage_id)
            new_actions.append(act)

            eff_trail_pct = _effective_trailing_sl_pct(strat_code, trailing_sl_pct)
            notif_title = (
                f"Auto Paper Research Trade: {sym} ({strat_code})"
                if is_research_trade
                else f"Auto Paper Trade: {sym} ({strat_code})"
            )
            await notifier.emit(
                db,
                user_id=uid,
                event_type=NotificationType.ORDER_ACCEPTED,
                severity="INFO",
                title=notif_title,
                message=(
                    f"{research_prefix}{source_tag.replace('_', ' ')} ({score_pct:.1f}% > {min_conf:.0f}%) · "
                    f"{fill_detail} · Trail {eff_trail_pct}%"
                ),
                dedup_key=f"auto-paper-{sym}-{strat_code}-{utc_now().strftime('%Y%m%d%H%M')}",
                payload={
                    "mode": "PAPER",
                    "paper_research": is_research_trade,
                    "auto_traded": True,
                    "instrument": sym,
                    "strategy_code": strat_code,
                    "strategy_name": cand.get("strategy_name"),
                    "holding_mode": eff_holding,
                    "score": score_pct,
                    "composite_score": comp_score,
                    "lots": target_lots,
                    "trailing_sl_pct": str(eff_trail_pct),
                    "trading_symbol": exec_res.get("trading_symbol"),
                    "average_fill_price": exec_res.get("average_fill_price"),
                    "basket_id": exec_res.get("basket_id"),
                    "paper_position_id": opened_pos_id,
                    "legs": exec_res.get("legs") or cand.get("legs") or [],
                    "source": source_tag,
                },
            )
            await record_audit_log(
                db,
                action="PAPER_AUTO_TRADE_RESEARCH_EXECUTED" if is_research_trade else "PAPER_AUTO_TRADE_EXECUTED",
                resource_type="paper_order",
                actor_user_id=uid,
                details={
                    "instrument": sym,
                    "strategy_code": strat_code,
                    "source": source_tag,
                    "paper_research": is_research_trade,
                    "score_pct": score_pct,
                    "composite_score": comp_score,
                    "lots": target_lots,
                    "execution": exec_res,
                },
            )
        except SafetyViolationError as exc:
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status="SKIPPED_RISK",
                reason=str(exc),
            )
            skipped.append(act)
            new_actions.append(act)
        except Exception as exc:
            await db.rollback()
            logger.warning("paper_auto_trade_candidate_failed", symbol=sym, strategy=strat_code, error=str(exc))
            act = _build_action_entry(
                instrument=sym,
                strategy_code=strat_code,
                source=source_name,
                score_pct=score_pct,
                status="SKIPPED_ERROR",
                reason=str(exc),
            )
            skipped.append(act)
            new_actions.append(act)

    if not executed and not skipped and near_misses:
        near_misses.sort(key=lambda x: x[0], reverse=True)
        top_score, top_sym, top_src = near_misses[0]
        near_act = _build_action_entry(
            instrument=top_sym,
            strategy_code="THRESHOLD_FILTER",
            source=top_src,
            score_pct=top_score,
            status="SKIPPED_BELOW_CONFIDENCE",
            reason=f"Top signal {top_score:.1f}% <= {min_conf:.0f}% threshold",
        )
        new_actions.append(near_act)

    lifecycle_note = f", closed {len(lifecycle_closed)}" if lifecycle_closed else ""
    summary = f"Executed {len(executed)}{lifecycle_note}, skipped {len(skipped)} (>{min_conf:.0f}% filter)"
    async with acquire_sqlite_write_lock(db):
        # S2 shadow ledger: record EVERY generated candidate (taken, vetoed, WAIT,
        # capital-infeasible) for counterfactual settlement inside the same lock
        # as commit so SQLite write locks are always acquired after _SQLITE_WRITE_LOCKS.
        try:
            regime_by_symbol = {
                sym: str((ai_map.get(sym) or {}).get("market_regime") or "UNKNOWN") for sym in strat_map
            }
            all_records = [rec for recs in strat_map.values() for rec in recs]
            if all_records:
                await shadow_record_candidates(
                    db,
                    all_records,
                    source="PAPER",
                    user_id=uid,
                    capital_inr=profile_capital_inr,
                    risk_pct=profile_risk_pct,
                    regime_by_symbol=regime_by_symbol,
                )
        except Exception:
            logger.warning("shadow_record_candidates_failed", exc_info=True)

        if executed_candidate_refs:
            await shadow_mark_executed(
                db, executed_candidate_refs, journal_linkage=executed_journal_linkage
            )

        profile_row = await db.scalar(select(RiskProfile).where(RiskProfile.user_id == uid))
        if profile_row is not None:
            profile_row.peak_equity_inr = dd_peak_equity_inr
            profile_row.peak_drawdown_halved = dd_peak_drawdown_halved
        await _persist_auto_trade_state(db, uid, new_actions, summary=summary)
        await db.commit()

    if executed:
        await publish_ws_event(
            f"user:{uid}:positions",
            "PAPER_AUTO_TRADED",
            {"user_id": str(uid), "executed_count": len(executed)},
        )

    return {
        "enabled": True,
        "min_confidence": min_conf,
        "executed": executed,
        "skipped": skipped,
        "lifecycle_closed": lifecycle_closed,
        "summary": summary,
    }


async def _persist_auto_trade_state(
    db: AsyncSession,
    user_id: uuid.UUID,
    new_actions: list[dict[str, Any]],
    *,
    summary: str,
) -> None:
    row = await db.scalar(
        select(UserSetting).where(
            UserSetting.user_id == user_id,
            UserSetting.setting_key == AUTO_TRADE_STATE_KEY,
        )
    )
    prev_actions: list[dict[str, Any]] = []
    if row and isinstance(row.setting_value, dict):
        prev_actions = list(row.setting_value.get("recent_actions") or [])
    merged_actions = (new_actions + prev_actions)[:60]
    now = utc_now()
    await _upsert_user_setting(
        db,
        user_id=user_id,
        setting_key=AUTO_TRADE_STATE_KEY,
        setting_value={
            "last_run_at": now.isoformat(),
            "last_run_ist": format_ist_iso(now),
            "last_summary": summary,
            "recent_actions": merged_actions,
        },
    )
