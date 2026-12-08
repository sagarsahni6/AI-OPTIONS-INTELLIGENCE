from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.brokers.factory import get_broker_adapter
from app.core.config import TradingMode, get_settings
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.database.session import get_session_factory
from app.models.market import Instrument
from app.models.user import User
from app.notifications.service import NotificationEvent, NotificationService, NotificationType
from app.paper_trading.auto_trader import DEFAULT_AUTO_WATCHLIST, get_auto_trade_config, maybe_auto_trade_for_user
from app.risk.kill_switch import get_or_create_risk_profile
from app.strategies.engine import StrategyEngine

logger = get_logger(__name__)

DEFAULT_SCAN_WATCHLIST = list(DEFAULT_AUTO_WATCHLIST)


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
    strat = str(top.get("strategy_code") or "SETUP")
    strat_name = str(top.get("strategy_name") or strat.replace("_", " ").title())
    score = float(top.get("quality_score") or 0.0)
    cap_ok = bool(top.get("capital_feasible"))
    cap_tag = "" if cap_ok else " · Exceeds Risk/Exposure Cap"
    legs = list(top.get("legs") or [])
    legs_summary = ", ".join(
        f"{leg.get('side')} {leg.get('trading_symbol')}" for leg in legs[:2] if leg.get("trading_symbol")
    )
    if len(legs) > 2:
        legs_summary += f" (+{len(legs) - 2} legs)"
    regime_label = (regime or "WAIT").replace("_", " ")
    msg = (
        f"{top.get('direction')} · {regime_label}"
        f"{f' · {legs_summary}' if legs_summary else ''} · "
        f"Entry ₹{top.get('proposed_entry_price')} · SL ₹{top.get('stop_loss_price')} · "
        f"Target ₹{top.get('target_price')} · R:R {top.get('reward_to_risk')} · Score {score:.1f}/100{cap_tag}"
    )
    for uid in user_ids:
        ev = await notifier.emit(
            db,
            user_id=uid,
            event_type=NotificationType.NEW_OPPORTUNITY,
            severity="INFO",
            title=f"Strategy Setup: {underlying.upper()} ({strat_name})",
            message=msg,
            dedup_key=f"strat-opp-{underlying.upper()}-{strat}-{dedup_bucket}",
            payload={
                "instrument": underlying.upper(),
                "strategy_code": strat,
                "strategy_name": strat_name,
                "direction": top.get("direction"),
                "regime": regime,
                "market_regime": regime,
                "spot_price": spot_price,
                "score": score,
                "holding_mode": top.get("holding_mode"),
                "trading_style": top.get("trading_style"),
                "proposed_entry_price": top.get("proposed_entry_price"),
                "stop_loss_price": top.get("stop_loss_price"),
                "target_price": top.get("target_price"),
                "reward_to_risk": top.get("reward_to_risk"),
                "suggested_lots": top.get("suggested_lots"),
                "max_loss_per_lot_inr": top.get("max_loss_per_lot_inr"),
                "max_profit_per_lot_inr": top.get("max_profit_per_lot_inr"),
                "estimated_margin_per_lot_inr": top.get("estimated_margin_per_lot_inr"),
                "prob_of_profit_pct": top.get("prob_of_profit_pct"),
                "breakevens": top.get("breakevens") or [],
                "legs": legs,
                "capital_feasible": cap_ok,
                "sizing_note": top.get("sizing_note"),
                "candidate_id": top.get("candidate_id"),
                "signal_id": top.get("signal_id"),
                "source": "strategy_engine",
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
    if effective_targets is None and user_ids:
        user_cfg = await get_auto_trade_config(db, user_ids[0])
        effective_targets = list(user_cfg.get("scan_watchlist") or DEFAULT_SCAN_WATCHLIST)
    if not effective_targets:
        effective_targets = list(DEFAULT_SCAN_WATCHLIST)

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

    profile = await get_or_create_risk_profile(db, user_ids[0]) if user_ids else None
    eff_cap = profile.capital_inr if profile is not None else None
    eff_risk_pct = min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct) if profile is not None else None

    candidates_by_sym: dict[str, list[dict[str, Any]]] = {}
    strategy_out_by_sym: dict[str, dict[str, Any]] = {}
    notified_pairs: set[tuple[str, str]] = set()
    for sym in effective_targets:
        try:
            strat_out = await strat_engine.generate_candidates(
                db,
                underlying=sym,
                timeframe=timeframe,
                capital_inr=eff_cap,
                risk_pct=eff_risk_pct,
            )
            cands = list(strat_out.get("candidates") or [])
            candidates_by_sym[sym.upper()] = cands
            strategy_out_by_sym[sym.upper()] = strat_out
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

    qualifying_ai_targets: list[str] = [
        sym
        for sym in effective_targets
        if any(
            c.get("status") == "CANDIDATE"
            and not c.get("veto_reasons")
            and bool(c.get("capital_feasible", True))
            and float(c.get("quality_score") or 0.0) >= 60.0
            for c in (candidates_by_sym.get(sym.upper()) or [])
        )
    ]
    ai_targets = qualifying_ai_targets if qualifying_ai_targets else (effective_targets[:3] if force else [])
    for sym in ai_targets:
        try:
            res = await orch.analyze_instrument(
                db,
                underlying=sym,
                timeframe=timeframe,
                force=force,
                capital_inr=eff_cap,
                risk_pct=eff_risk_pct,
                precomputed_strategy_out=strategy_out_by_sym.get(sym.upper()),
            )
            results.append(res)
            opp_strat = str((res.get("opportunity") or {}).get("strategy_code") or "")
            opp_decision = str((res.get("analysis") or {}).get("decision") or "")
            if opp_decision == "CANDIDATE" and (sym.upper(), opp_strat) in notified_pairs:
                continue
            evs_ai = await notify_from_analysis(
                db,
                result=res,
                user_ids=user_ids,
                dedup_bucket=bucket,
            )
            emitted_count += len(evs_ai)
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.warning("ai_scan_symbol_failed", symbol=sym, error=str(exc))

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
                await db.commit()
                if auto_res.get("enabled"):
                    auto_traded_count += len(auto_res.get("executed") or [])
                    auto_trade_results.append({"user_id": str(uid), **auto_res})
            except Exception as exc:
                await db.rollback()
                logger.warning("paper_auto_trade_user_failed", user_id=str(uid), error=str(exc))

    await db.commit()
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
    targets = instruments
    if db is not None:
        return await _execute_scan_with_session(
            db, targets=targets, timeframe=timeframe, force=force, target_user_id=target_user_id
        )

    session_factory = get_session_factory()
    async with session_factory() as owned_db:
        return await _execute_scan_with_session(
            owned_db, targets=targets, timeframe=timeframe, force=force, target_user_id=target_user_id
        )
