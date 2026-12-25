from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.ai.learning import compute_learning_scoreboard
from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.analytics.service import AnalyticsService
from app.brokers.factory import get_broker_adapter
from app.core.config import TradingMode, get_settings
from app.core.locks import acquire_sqlite_write_lock
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.database.session import get_session_factory
from app.intel.market_pulse import get_market_pulse
from app.intel.service import get_intel_context
from app.models.ai import AIAnalysis
from app.models.market import Instrument, InstrumentExpiry
from app.models.user import User
from app.notifications.service import NotificationEvent, NotificationService, NotificationType
from app.paper_trading.auto_trader import DEFAULT_AUTO_WATCHLIST, get_auto_trade_config, maybe_auto_trade_for_user
from app.regimes.lab import record_regime_lab_snapshot_from_context
from app.risk.kill_switch import get_or_create_risk_profile
from app.risk.profit_gates import apply_due_risk_limit_updates
from app.strategies.engine import StrategyEngine
from app.strategies.gamma_blast import rank_symbols_by_expiry_dte
from app.strategies.registry import sync_strategy_catalog

logger = get_logger(__name__)

DEFAULT_SCAN_WATCHLIST = list(DEFAULT_AUTO_WATCHLIST)
_SCAN_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
_LIVE_INDEX_PRIORITY: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "FINNIFTY")
_LIVE_ROTATE_CURSOR: int = 0


def _select_live_angel_batch(targets: list[str], *, batch_size: int = 8) -> list[str]:
    """Bound a single live Angel One scan cycle to indices + a rotating slice of F&O stocks."""
    global _LIVE_ROTATE_CURSOR
    if len(targets) <= batch_size:
        return targets
    pinned = [s for s in targets if s.upper() in _LIVE_INDEX_PRIORITY]
    rest = [s for s in targets if s.upper() not in _LIVE_INDEX_PRIORITY]
    room = max(0, batch_size - len(pinned))
    if not rest or room <= 0:
        return pinned[:batch_size]
    start = _LIVE_ROTATE_CURSOR % len(rest)
    rotated = [rest[(start + i) % len(rest)] for i in range(min(room, len(rest)))]
    _LIVE_ROTATE_CURSOR = (start + room) % len(rest)
    return pinned + rotated


def _get_scan_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _SCAN_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _SCAN_LOCKS[loop] = lock
    return lock


_EXTERNAL_SCAN_COUNTS: dict[int, int] = {}


@contextlib.contextmanager
def external_scan_active() -> Iterator[None]:
    """Mark an external scan (e.g. equity-delivery) active on this loop so
    background F&O scanning and the history recorder yield historical quota."""
    loop_id = id(asyncio.get_running_loop())
    _EXTERNAL_SCAN_COUNTS[loop_id] = _EXTERNAL_SCAN_COUNTS.get(loop_id, 0) + 1
    try:
        yield
    finally:
        rem = _EXTERNAL_SCAN_COUNTS.get(loop_id, 1) - 1
        if rem <= 0:
            _EXTERNAL_SCAN_COUNTS.pop(loop_id, None)
        else:
            _EXTERNAL_SCAN_COUNTS[loop_id] = rem


def is_scan_in_progress() -> bool:
    """Return True if an opportunity or external scan is active on this loop."""
    try:
        loop = asyncio.get_running_loop()
        lock = _SCAN_LOCKS.get(loop)
        return bool((lock is not None and lock.locked()) or _EXTERNAL_SCAN_COUNTS.get(id(loop), 0) > 0)
    except RuntimeError:
        return False


def _votes_from_result(result: dict[str, Any]) -> tuple[list[dict[str, Any]], float | None]:
    """Agent votes + effective independent votes from an orchestrator result.

    Prefers the serialized ``agent_votes``; falls back to deriving votes from
    raw ``agent_outputs`` envelopes (older cached payloads). Never fabricates
    votes for agents that did not run.
    """
    votes = result.get("agent_votes")
    if not isinstance(votes, list):
        votes = []
        sign = {"BULLISH": 1.0, "BEARISH": -1.0, "NEUTRAL": 0.0}
        for key, env in sorted((result.get("agent_outputs") or {}).items()):
            if not isinstance(env, dict):
                continue
            bias = str(env.get("bias") or "NEUTRAL").upper()
            try:
                confidence = max(0, min(100, int(env.get("confidence") or 0)))
            except (TypeError, ValueError):
                confidence = 0
            votes.append(
                {
                    "agent_key": key,
                    "recommendation": bias,
                    "confidence": confidence,
                    "score": round(confidence * sign.get(bias, 0.0), 1),
                    "recommended_strategy_code": env.get("recommended_strategy_code"),
                }
            )
    effective = result.get("effective_independent_votes")
    if effective is None:
        effective = (result.get("consensus") or {}).get("effective_independent_votes")
    try:
        effective_val = float(effective) if effective is not None else None
    except (TypeError, ValueError):
        effective_val = None
    return list(votes), effective_val


async def notify_from_analysis(
    db: AsyncSession,
    *,
    result: dict[str, Any],
    user_ids: list[uuid.UUID],
    dedup_bucket: str,
) -> list[NotificationEvent]:
    """Emit structured trade suggestion or alert notifications from an orchestrator scan result."""
    notifier = NotificationService()
    analysis = result.get("analysis") or {}
    opp = result.get("opportunity") or {}
    agent_votes, effective_votes = _votes_from_result(result)
    sym = str(analysis.get("instrument") or "UNKNOWN")
    decision = str(analysis.get("decision") or "WAIT")
    score = float(opp.get("quality_score") or 0.0)
    confidence = int(analysis.get("confidence") or 0)
    strat = str(opp.get("strategy_code") or "SETUP")
    emitted: list[NotificationEvent] = []

    if decision == "CANDIDATE" and (score >= 55.0 or confidence >= 65):
        entry_rng = opp.get("entry_range") or "-"
        sl_px = opp.get("stop_loss_price") or "-"
        tgt_px = opp.get("target_price") or "-"
        rr = opp.get("reward_to_risk") or "-"
        msg = (
            f"{analysis.get('bias')} bias ({confidence}% conf) · Entry {entry_rng} · "
            f"SL ₹{sl_px} · Target ₹{tgt_px} · R:R {rr} · Score {score:.1f}/100"
        )
        for uid in user_ids:
            ev = await notifier.emit(
                db,
                user_id=uid,
                event_type=NotificationType.NEW_OPPORTUNITY,
                severity="INFO",
                title=f"Trade Suggestion: {sym} ({strat})",
                message=msg,
                dedup_key=f"scan-opp-{sym}-{strat}-{dedup_bucket}",
                payload={
                    "instrument": sym,
                    "strategy_code": strat,
                    "strategy_name": opp.get("strategy_name"),
                    "direction": analysis.get("bias"),
                    "market_regime": analysis.get("market_regime"),
                    "score": score,
                    "confidence": confidence,
                    "spot_price": opp.get("spot_price"),
                    "entry_range": entry_rng,
                    "proposed_entry_price": opp.get("proposed_entry_price"),
                    "stop_loss_price": sl_px,
                    "target_price": tgt_px,
                    "reward_to_risk": rr,
                    "holding_mode": opp.get("holding_mode"),
                    "trading_style": opp.get("trading_style"),
                    "suggested_lots": opp.get("suggested_lots"),
                    "max_loss_per_lot_inr": opp.get("max_loss_inr"),
                    "estimated_margin_per_lot_inr": opp.get("estimated_margin_per_lot_inr"),
                    "prob_of_profit_pct": opp.get("prob_of_profit_pct"),
                    "breakevens": opp.get("breakevens"),
                    "capital_feasible": opp.get("capital_feasible"),
                    "sizing_note": opp.get("sizing_note"),
                    "legs": opp.get("legs") or [],
                    "expiry_date": opp.get("expiry_date"),
                    "analysis_id": analysis.get("analysis_id"),
                    "agent_votes": agent_votes,
                    "effective_independent_votes": effective_votes,
                    "source": "ai_scan",
                },
            )
            if ev is not None:
                emitted.append(ev)
    elif decision in {"WAIT", "REJECT"}:
        flags = [str(f) for f in (analysis.get("risk_flags") or [])]
        if "STALE" in str(analysis.get("data_quality") or "") or any("EVENT" in f for f in flags):
            reason_tag = ", ".join(flags) if flags else str(analysis.get("data_quality") or "HALTED")
            for uid in user_ids:
                ev = await notifier.emit(
                    db,
                    user_id=uid,
                    event_type=(
                        NotificationType.MARKET_DATA_STALE
                        if "STALE" in str(analysis.get("data_quality") or "")
                        else NotificationType.OPPORTUNITY_REJECTED
                    ),
                    severity="WARNING",
                    title=f"Signal Blocked: {sym}",
                    message=f"{reason_tag} prevented candidate generation ({analysis.get('market_regime')}).",
                    dedup_key=f"scan-warn-{sym}-{dedup_bucket}",
                    payload={
                        "instrument": sym,
                        "flags": flags,
                        "market_regime": analysis.get("market_regime"),
                        "analysis_id": analysis.get("analysis_id"),
                        "agent_votes": agent_votes,
                        "effective_independent_votes": effective_votes,
                        "source": "ai_scan",
                    },
                )
                if ev is not None:
                    emitted.append(ev)
    return emitted


async def notify_from_strategy_candidates(
    db: AsyncSession,
    *,
    underlying: str,
    regime: str,
    candidates: list[dict[str, Any]],
    user_ids: list[uuid.UUID],
    dedup_bucket: str,
    spot_price: str | None = None,
    require_feasible: bool = False,
) -> list[NotificationEvent]:
    """Emit trade suggestion notifications from deterministic StrategyEngine candidates."""
    notifier = NotificationService()
    emitted: list[NotificationEvent] = []
    ready = [
        c
        for c in candidates
        if str(c.get("status")) in {"READY", "CANDIDATE"} and float(c.get("quality_score") or 0) >= 55.0
    ]
    if not ready:
        return emitted
    feasible_ready = [c for c in ready if c.get("capital_feasible")]
    if require_feasible and not feasible_ready:
        return emitted
    top = feasible_ready[0] if feasible_ready else ready[0]
    pool = feasible_ready if require_feasible else ready
    gb_cand = next((c for c in pool if str(c.get("strategy_code") or "") == "EXPIRY_GAMMA_BLAST"), None)

    to_emit: list[tuple[NotificationType, dict[str, Any]]] = []
    if gb_cand is not None:
        to_emit.append((NotificationType.GAMMA_BLAST_ALERT, gb_cand))
    if top is not None and top is not gb_cand:
        to_emit.append((NotificationType.NEW_OPPORTUNITY, top))

    regime_label = (regime or "WAIT").replace("_", " ")
    for ev_type, cand in to_emit:
        strat = str(cand.get("strategy_code") or "SETUP")
        strat_name = str(cand.get("strategy_name") or strat.replace("_", " ").title())
        score = float(cand.get("quality_score") or 0.0)
        cap_ok = bool(cand.get("capital_feasible"))
        cap_tag = "" if cap_ok else " · Exceeds Risk/Exposure Cap"
        legs = list(cand.get("legs") or [])
        legs_summary = ", ".join(
            f"{leg.get('side')} {leg.get('trading_symbol')}" for leg in legs[:2] if leg.get("trading_symbol")
        )
        if len(legs) > 2:
            legs_summary += f" (+{len(legs) - 2} legs)"
        sb = cand.get("score_breakdown") or {}
        gb_data = sb.get("gamma_blast") if isinstance(sb, dict) else None
        acc_str = ""
        if ev_type == NotificationType.GAMMA_BLAST_ALERT and isinstance(gb_data, dict):
            accs = gb_data.get("accelerators_met") or []
            if accs:
                acc_str = f" · {'+'.join(accs)}"
        msg = (
            f"{cand.get('direction')} · {regime_label}"
            f"{acc_str}"
            f"{f' · {legs_summary}' if legs_summary else ''} · "
            f"Entry ₹{cand.get('proposed_entry_price')} · SL ₹{cand.get('stop_loss_price')} · "
            f"Target ₹{cand.get('target_price')} · R:R {cand.get('reward_to_risk')} · Score {score:.1f}/100{cap_tag}"
        )
        title = (
            f"Gamma Blast Alert: {underlying.upper()} ({cand.get('direction')})"
            if ev_type == NotificationType.GAMMA_BLAST_ALERT
            else f"Strategy Setup: {underlying.upper()} ({strat_name})"
        )
        dedup_prefix = "gamma-blast" if ev_type == NotificationType.GAMMA_BLAST_ALERT else "strat-opp"
        for uid in user_ids:
            ev = await notifier.emit(
                db,
                user_id=uid,
                event_type=ev_type,
                severity="WARNING" if ev_type == NotificationType.GAMMA_BLAST_ALERT else "INFO",
                title=title,
                message=msg,
                dedup_key=f"{dedup_prefix}-{underlying.upper()}-{strat}-{dedup_bucket}",
                payload={
                    "instrument": underlying.upper(),
                    "strategy_code": strat,
                    "strategy_name": strat_name,
                    "direction": cand.get("direction"),
                    "regime": regime,
                    "market_regime": regime,
                    "spot_price": spot_price,
                    "score": score,
                    "holding_mode": cand.get("holding_mode"),
                    "trading_style": cand.get("trading_style"),
                    "proposed_entry_price": cand.get("proposed_entry_price"),
                    "stop_loss_price": cand.get("stop_loss_price"),
                    "target_price": cand.get("target_price"),
                    "reward_to_risk": cand.get("reward_to_risk"),
                    "suggested_lots": cand.get("suggested_lots"),
                    "max_loss_per_lot_inr": cand.get("max_loss_per_lot_inr"),
                    "max_profit_per_lot_inr": cand.get("max_profit_per_lot_inr"),
                    "estimated_margin_per_lot_inr": cand.get("estimated_margin_per_lot_inr"),
                    "prob_of_profit_pct": cand.get("prob_of_profit_pct"),
                    "breakevens": cand.get("breakevens") or [],
                    "legs": legs,
                    "gamma_blast": gb_data,
                    "capital_feasible": cap_ok,
                    "sizing_note": cand.get("sizing_note"),
                    "candidate_id": cand.get("candidate_id"),
                    "signal_id": cand.get("signal_id"),
                    "source": (
                        "gamma_blast_radar"
                        if ev_type == NotificationType.GAMMA_BLAST_ALERT
                        else "strategy_engine"
                    ),
                },
            )
            if ev is not None:
                emitted.append(ev)
    return emitted


async def _execute_scan_with_session(
    db: AsyncSession,
    *,
    targets: list[str] | None,
    timeframe: str,
    force: bool,
    target_user_id: uuid.UUID | None,
) -> dict[str, Any]:
    broker = get_broker_adapter()
    orch = MultiAgentOrchestrator(broker=broker)
    strat_engine = StrategyEngine(broker)
    results: list[dict[str, Any]] = []
    emitted_count = 0

    now = utc_now()
    bucket = now.strftime("%Y%m%d%H%M%S") if force else now.strftime("%Y%m%d%H")

    if target_user_id is not None:
        user_ids = [target_user_id]
    else:
        user_ids = list(
            (
                await db.scalars(
                    select(User.id).where(User.is_active.is_(True), User.role.in_(["ADMIN", "TRADER"]))
                )
            ).all()
        )

    effective_targets = list(targets) if targets else None
    user_cfg: dict[str, Any] = {}
    if user_ids:
        user_cfg = await get_auto_trade_config(db, user_ids[0])
    if effective_targets is None and user_ids:
        effective_targets = list(user_cfg.get("scan_watchlist") or DEFAULT_SCAN_WATCHLIST)
    if not effective_targets:
        effective_targets = list(DEFAULT_SCAN_WATCHLIST)
    ai_min_conf = max(60.0, float(user_cfg.get("min_confidence") or 60.0))
    # Paper-only EV calibration is requested explicitly and only while the
    # runtime is PAPER with live execution disabled; the engine re-checks.
    _scan_settings = get_settings()
    scan_execution_mode = (
        "PAPER"
        if _scan_settings.trading_mode == TradingMode.PAPER and not _scan_settings.live_execution_enabled
        else None
    )

    active_underlyings = set(
        (
            await db.scalars(
                select(Instrument.underlying_name).where(
                    Instrument.is_active.is_(True),
                    Instrument.underlying_name.in_(effective_targets),
                )
            )
        ).all()
    )
    if active_underlyings:
        effective_targets = [s for s in effective_targets if s in active_underlyings]

    # Fast-lane priority: scan 0-2 DTE symbols ahead of far-dated expiries
    today_ist = now.astimezone(IST).date()
    exp_rows = (
        await db.execute(
            select(InstrumentExpiry.underlying_name, func.min(InstrumentExpiry.expiry_date))
            .where(
                InstrumentExpiry.underlying_name.in_(effective_targets),
                InstrumentExpiry.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                InstrumentExpiry.is_active.is_(True),
                InstrumentExpiry.expiry_date >= today_ist,
            )
            .group_by(InstrumentExpiry.underlying_name)
        )
    ).all()
    min_exp_map = {str(sym).upper(): exp_dt for sym, exp_dt in exp_rows if exp_dt is not None}
    effective_targets = rank_symbols_by_expiry_dte(effective_targets, min_exp_map, today_ist=today_ist)

    is_live_angel = (
        getattr(broker, "adapter_name", "mock") == "angel_one"
        and get_settings().environment != "test"
    )
    if targets is None and is_live_angel and len(effective_targets) > 4:
        effective_targets = _select_live_angel_batch(effective_targets, batch_size=4)

    scan_clock = asyncio.get_running_loop().time
    scan_started = scan_clock()

    # Activate due queued next-session risk-limit updates (e.g. a capital
    # raise) in the scan path itself. Previously only the auto-trader,
    # approval/paper engines and Risk API applied them, so with auto-trade
    # off and the Risk page unopened a due update never took effect and
    # every scan kept sizing against the stale capital.
    profile = None
    _applied_due_updates = False
    for _uid in user_ids:
        _profile = await get_or_create_risk_profile(db, _uid)
        if await apply_due_risk_limit_updates(db, _profile, today_ist=today_ist):
            _applied_due_updates = True
        if profile is None:
            profile = _profile
    if _applied_due_updates:
        await db.commit()
    # Capture now: per-symbol tasks run in fresh sessions after commits that
    # expire ORM instances; touching profile.user_id there lazy-loads.
    profile_user_id = profile.user_id if profile is not None else None
    eff_cap = profile.capital_inr if profile is not None else None
    eff_risk_pct = min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct) if profile is not None else None

    versions_by_code = await sync_strategy_catalog(db)
    t_pre = scan_clock()
    shared_intel: dict[str, Any] = {}
    try:
        shared_intel = await get_intel_context(db)
    except Exception:
        shared_intel = {}
    t_intel = scan_clock()
    shared_pulse: dict[str, Any] = {}
    try:
        shared_pulse = await get_market_pulse(db, broker)
    except Exception:
        shared_pulse = {}
    t_pulse = scan_clock()
    shared_scoreboard: dict[str, Any] = {}
    if get_settings().adaptive_learning_enabled:
        try:
            shared_scoreboard = await compute_learning_scoreboard(db, lookback_days=45)
        except Exception:
            shared_scoreboard = {}
    t_sb = scan_clock()
    logger.info(
        "trade_suggestion_scan_preloop_timing",
        intel_ms=int((t_intel - t_pre) * 1000),
        pulse_ms=int((t_pulse - t_intel) * 1000),
        scoreboard_ms=int((t_sb - t_pulse) * 1000),
        targets=effective_targets,
    )

    preloaded_contexts: dict[str, dict[str, Any]] = {}
    if len(effective_targets) > 1 and not is_live_angel and get_settings().environment != "test":
        ctx_sem = asyncio.Semaphore(2 if is_live_angel else 6)
        ctx_factory = get_session_factory()
        analytics_svc = AnalyticsService(broker)

        async def _build_ctx_task(sym: str) -> tuple[str, dict[str, Any] | None]:
            if is_live_angel and (scan_clock() - scan_started) > 35.0:
                return sym.upper(), None
            async with ctx_sem:
                if is_live_angel and (scan_clock() - scan_started) > 35.0:
                    return sym.upper(), None
                async with ctx_factory() as ctx_db:
                    try:
                        coro = analytics_svc.build_symbol_context(ctx_db, sym, timeframe=timeframe)
                        ctx_data = await (asyncio.wait_for(coro, timeout=18.0) if is_live_angel else coro)
                        return sym.upper(), ctx_data
                    except Exception as exc:
                        await ctx_db.rollback()
                        logger.debug("symbol_context_preload_failed", symbol=sym, error=str(exc))
                        return sym.upper(), None

        ctx_results = await asyncio.gather(*(_build_ctx_task(s) for s in effective_targets))
        for k_sym, ctx_val in ctx_results:
            if ctx_val is not None:
                preloaded_contexts[k_sym] = ctx_val

    candidates_by_sym: dict[str, list[dict[str, Any]]] = {}
    strategy_out_by_sym: dict[str, dict[str, Any]] = {}
    notified_pairs: set[tuple[str, str]] = set()
    db_bind = getattr(db, "bind", None)
    use_isolated_sym_db = (
        get_settings().environment != "test"
        and isinstance(db_bind, AsyncEngine)
        and ":memory:" not in str(getattr(db_bind, "url", ""))
    )
    for sym in effective_targets:
        if is_live_angel and strategy_out_by_sym and (scan_clock() - scan_started) > 150.0:
            break
        if use_isolated_sym_db:
            assert isinstance(db_bind, AsyncEngine)
            async with AsyncSession(bind=db_bind, expire_on_commit=False, autoflush=False) as sym_db:
                try:
                    strat_coro = strat_engine.generate_candidates(
                        sym_db,
                        user_id=user_ids[0] if user_ids else None,
                        underlying=sym,
                        timeframe=timeframe,
                        capital_inr=eff_cap,
                        risk_pct=eff_risk_pct,
                        use_fast_cost_estimate=True,
                        versions_by_code=None,
                        preloaded_context=preloaded_contexts.get(sym.upper()),
                        preloaded_pulse=shared_pulse,
                        preloaded_intel=shared_intel,
                        preloaded_scoreboard=shared_scoreboard,
                        execution_mode=scan_execution_mode,
                    )
                    strat_out = await (asyncio.wait_for(strat_coro, timeout=60.0) if is_live_angel else strat_coro)
                    cands = list(strat_out.get("candidates") or [])
                    candidates_by_sym[sym.upper()] = cands
                    strategy_out_by_sym[sym.upper()] = strat_out
                    lab_ctx = preloaded_contexts.get(sym.upper())
                    async with acquire_sqlite_write_lock(sym_db):
                        if lab_ctx is not None:
                            try:
                                async with sym_db.begin_nested():
                                    await record_regime_lab_snapshot_from_context(
                                        sym_db,
                                        context=lab_ctx,
                                        pulse=shared_pulse,
                                        intel=shared_intel,
                                        source="SCAN",
                                    )
                            except Exception as exc:
                                logger.debug("regime_lab_snapshot_skipped", symbol=sym, error=str(exc))
                        evs_strat = await notify_from_strategy_candidates(
                            sym_db,
                            underlying=sym,
                            regime=str(strat_out.get("market_regime") or strat_out.get("regime") or "WAIT"),
                            candidates=cands,
                            user_ids=user_ids,
                            dedup_bucket=bucket,
                            spot_price=str(strat_out.get("spot_price") or "") or None,
                            require_feasible=not force,
                        )
                        for ev in evs_strat:
                            p = ev.payload or {}
                            notified_pairs.add(
                                (str(p.get("instrument") or sym).upper(), str(p.get("strategy_code") or ""))
                            )
                        emitted_count += len(evs_strat)
                        await sym_db.commit()
                except Exception as exc:
                    await sym_db.rollback()
                    logger.warning("strategy_scan_symbol_failed", symbol=sym, error=str(exc) or type(exc).__name__)
            continue

        try:
            strat_coro_fb = strat_engine.generate_candidates(
                db,
                user_id=user_ids[0] if user_ids else None,
                underlying=sym,
                timeframe=timeframe,
                capital_inr=eff_cap,
                risk_pct=eff_risk_pct,
                use_fast_cost_estimate=True,
                versions_by_code=versions_by_code,
                preloaded_context=preloaded_contexts.get(sym.upper()),
                preloaded_pulse=shared_pulse,
                preloaded_intel=shared_intel,
                preloaded_scoreboard=shared_scoreboard,
                execution_mode=scan_execution_mode,
            )
            strat_out = await (asyncio.wait_for(strat_coro_fb, timeout=60.0) if is_live_angel else strat_coro_fb)
            cands = list(strat_out.get("candidates") or [])
            candidates_by_sym[sym.upper()] = cands
            strategy_out_by_sym[sym.upper()] = strat_out
            lab_ctx = preloaded_contexts.get(sym.upper())
            async with acquire_sqlite_write_lock(db):
                if lab_ctx is not None:
                    try:
                        async with db.begin_nested():
                            await record_regime_lab_snapshot_from_context(
                                db, context=lab_ctx, pulse=shared_pulse, intel=shared_intel, source="SCAN"
                            )
                    except Exception as exc:
                        logger.debug("regime_lab_snapshot_skipped", symbol=sym, error=str(exc))
                evs_strat = await notify_from_strategy_candidates(
                    db,
                    underlying=sym,
                    regime=str(strat_out.get("market_regime") or strat_out.get("regime") or "WAIT"),
                    candidates=cands,
                    user_ids=user_ids,
                    dedup_bucket=bucket,
                    spot_price=str(strat_out.get("spot_price") or "") or None,
                    require_feasible=not force,
                )
                for ev in evs_strat:
                    p = ev.payload or {}
                    notified_pairs.add((str(p.get("instrument") or sym).upper(), str(p.get("strategy_code") or "")))
                emitted_count += len(evs_strat)
                await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.warning("strategy_scan_symbol_failed", symbol=sym, error=str(exc))
            try:
                versions_by_code = await sync_strategy_catalog(db)
            except Exception:
                pass

    fresh_ai_syms: set[str] = set()
    if not force:
        fresh_cutoff = to_utc(now) - timedelta(minutes=12)
        fresh_ai_syms = {
            str(s).upper()
            for s in (
                await db.scalars(
                    select(AIAnalysis.instrument)
                    .where(
                        AIAnalysis.instrument.in_(effective_targets),
                        AIAnalysis.created_at >= fresh_cutoff,
                    )
                    .order_by(desc(AIAnalysis.created_at))
                )
            ).all()
            if s
        }

    scored_ai_targets: list[tuple[float, int, str]] = []
    for sym in effective_targets:
        tradable_cands = [
            c
            for c in (candidates_by_sym.get(sym.upper()) or [])
            if (
                c.get("status") == "CANDIDATE"
                and c.get("asset_class") != "FUTURES"
                and bool(c.get("legs"))
                and not c.get("veto_reasons")
                and bool(c.get("capital_feasible", True))
                and (c.get("expected_value_inr") is None or float(c["expected_value_inr"]) > 0.0)
                and float(c.get("quality_score") or 0.0) > ai_min_conf
            )
        ]
        if not tradable_cands:
            continue
        is_idx = 1 if sym.upper() in {"NIFTY", "BANKNIFTY", "FINNIFTY"} else 0
        has_gamma = 1 if any(c.get("strategy_code") == "EXPIRY_GAMMA_BLAST" for c in tradable_cands) else 0
        best_score = max(float(c.get("quality_score") or 0.0) for c in tradable_cands)
        freshness_bonus = -14.0 if (sym.upper() in fresh_ai_syms and not has_gamma) else 0.0
        rank_score = best_score + (15.0 * has_gamma) + (4.0 * is_idx) + freshness_bonus
        scored_ai_targets.append((rank_score, is_idx, sym))

    scored_ai_targets.sort(key=lambda item: (item[0], item[1]), reverse=True)
    qualifying_ai_targets = [sym for _, _, sym in scored_ai_targets]
    max_cfg_targets = max(1, int(get_settings().ai_max_deep_candidates_per_scan))
    if is_live_angel:
        cap = 4 if force else 3
        qualifying_ai_targets = qualifying_ai_targets[: min(max_cfg_targets, cap) if not force else cap]
    elif len(effective_targets) > 12:
        max_ai_targets = max(max_cfg_targets, 12) if force else max(max_cfg_targets, 8)
        qualifying_ai_targets = qualifying_ai_targets[:max_ai_targets]
    elif len(qualifying_ai_targets) > max_cfg_targets and not force:
        qualifying_ai_targets = qualifying_ai_targets[:max_cfg_targets]
    if force and len(qualifying_ai_targets) < min(3, len(effective_targets)):
        for sym in effective_targets:
            if sym not in qualifying_ai_targets:
                qualifying_ai_targets.append(sym)
            if len(qualifying_ai_targets) >= min(3, len(effective_targets)):
                break
    ai_targets = qualifying_ai_targets

    async def _run_ai_symbol_single(
        session: AsyncSession,
        sym: str,
    ) -> tuple[dict[str, Any] | None, int]:
        res = await orch.analyze_instrument(
            session,
            underlying=sym,
            timeframe=timeframe,
            force=force,
            deep_mode=True,
            capital_inr=eff_cap,
            risk_pct=eff_risk_pct,
            user_id=profile_user_id,
            precomputed_strategy_out=strategy_out_by_sym.get(sym.upper()),
            preloaded_context=preloaded_contexts.get(sym.upper()),
            preloaded_pulse=shared_pulse,
            preloaded_intel=shared_intel,
            preloaded_scoreboard=shared_scoreboard,
            versions_by_code=versions_by_code,
        )
        opp_strat = str((res.get("opportunity") or {}).get("strategy_code") or "")
        opp_decision = str((res.get("analysis") or {}).get("decision") or "")
        new_evs = 0
        if not (opp_decision == "CANDIDATE" and (sym.upper(), opp_strat) in notified_pairs):
            evs_ai = await notify_from_analysis(
                session,
                result=res,
                user_ids=user_ids,
                dedup_bucket=bucket,
            )
            new_evs = len(evs_ai)
        async with acquire_sqlite_write_lock(session):
            await session.commit()
        return res, new_evs

    if len(ai_targets) > 1 and get_settings().environment != "test":
        await orch.ensure_agent_metadata(db)
        sem = asyncio.Semaphore(2 if is_live_angel else 4)
        ai_timeout_s = 90.0 if force else 65.0
        session_factory = get_session_factory()

        async def _run_concurrent(sym: str) -> tuple[dict[str, Any] | None, int]:
            async with sem:
                async with session_factory() as task_db:
                    try:
                        coro = _run_ai_symbol_single(task_db, sym)
                        return await (asyncio.wait_for(coro, timeout=ai_timeout_s) if is_live_angel else coro)
                    except Exception as exc:
                        await task_db.rollback()
                        logger.warning("ai_scan_symbol_failed", symbol=sym, error=str(exc) or type(exc).__name__)
                        return None, 0

        gather_out = await asyncio.gather(*(_run_concurrent(sym) for sym in ai_targets))
        for res_item, ev_cnt in gather_out:
            if res_item is not None:
                results.append(res_item)
                emitted_count += ev_cnt
    else:
        for sym in ai_targets:
            try:
                res_item, ev_cnt = await _run_ai_symbol_single(db, sym)
                if res_item is not None:
                    results.append(res_item)
                    emitted_count += ev_cnt
            except Exception as exc:
                await db.rollback()
                logger.warning("ai_scan_symbol_failed", symbol=sym, error=str(exc) or type(exc).__name__)

    auto_trade_results: list[dict[str, Any]] = []
    auto_traded_count = 0
    if get_settings().trading_mode == TradingMode.PAPER:
        for uid in user_ids:
            try:
                auto_res = await maybe_auto_trade_for_user(
                    db,
                    broker=broker,
                    user_id=uid,
                    candidates_by_symbol=candidates_by_sym,
                    ai_results=results,
                    trigger_source="MANUAL" if force else "SCANNER",
                )
                async with acquire_sqlite_write_lock(db):
                    await db.commit()
                if auto_res.get("enabled"):
                    auto_traded_count += len(auto_res.get("executed") or [])
                    auto_trade_results.append({"user_id": str(uid), **auto_res})
            except Exception as exc:
                await db.rollback()
                logger.warning("paper_auto_trade_user_failed", user_id=str(uid), error=str(exc))

    async with acquire_sqlite_write_lock(db):
        await db.commit()
    duration_ms = int((scan_clock() - scan_started) * 1000)
    logger.info(
        "trade_suggestion_scan_completed",
        duration_ms=duration_ms,
        symbols_requested=len(effective_targets),
        symbols_scanned=len(strategy_out_by_sym),
        ai_analyzed_count=len(results),
        notifications_emitted=emitted_count,
        auto_traded_count=auto_traded_count,
        force=force,
    )
    return {
        "scanned_instruments": effective_targets,
        "ai_analyzed_count": len(results),
        "notifications_emitted": emitted_count,
        "auto_traded_count": auto_traded_count,
        "auto_trade_results": auto_trade_results,
        "results": results,
    }


async def run_trade_suggestion_scan(
    instruments: list[str] | None = None,
    timeframe: str = "5m",
    *,
    force: bool = False,
    target_user_id: uuid.UUID | None = None,
    db: AsyncSession | None = None,
) -> dict[str, Any]:
    """Scan watchlist across StrategyEngine + MultiAgentOrchestrator and push live trade suggestion alerts."""
    scan_lock = _get_scan_lock()
    skipped_payload = {
        "scanned_instruments": [],
        "ai_analyzed_count": 0,
        "notifications_emitted": 0,
        "auto_traded_count": 0,
        "auto_trade_results": [],
        "results": [],
        "skipped_reason": "SCAN_ALREADY_IN_PROGRESS",
    }
    acquired = False
    if scan_lock.locked():
        if not force:
            logger.info("trade_suggestion_scan_skipped_already_running")
            return skipped_payload
        try:
            await asyncio.wait_for(scan_lock.acquire(), timeout=10.0)
            acquired = True
        except TimeoutError:
            logger.info("trade_suggestion_scan_busy_timeout")
            return skipped_payload
    else:
        await scan_lock.acquire()
        acquired = True

    targets = instruments
    try:
        if db is not None:
            return await _execute_scan_with_session(
                db, targets=targets, timeframe=timeframe, force=force, target_user_id=target_user_id
            )

        session_factory = get_session_factory()
        async with session_factory() as owned_db:
            return await _execute_scan_with_session(
                owned_db, targets=targets, timeframe=timeframe, force=force, target_user_id=target_user_id
            )
    finally:
        if acquired and scan_lock.locked():
            scan_lock.release()
