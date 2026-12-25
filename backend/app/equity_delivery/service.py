"""Service layer for AI Equity Delivery (CNC): DB persistence, Risk checks, Live/Paper Execution & Trailing Monitor."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import case, desc, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import (
    BrokerAdapter,
    BrokerOrderRequest,
    BrokerOrderResult,
    BrokerQuote,
    MarginLegRequest,
)
from app.compliance.service import evaluate_live_compliance_gate
from app.core.cache import shared_cache
from app.core.config import TradingMode, get_settings
from app.core.exceptions import (
    AuthorizationError,
    BrokerError,
    ConflictError,
    NotFoundError,
    SafetyViolationError,
    ValidationError,
)
from app.core.locks import acquire_position_lock, acquire_sqlite_write_lock
from app.core.logging import get_logger
from app.core.market_session import get_nse_market_status
from app.core.time_utils import IST, to_ist, to_utc, utc_now
from app.equity_delivery.backtest_v2 import WalkForwardDeliveryBacktester
from app.equity_delivery.backtester import DeliveryBacktester
from app.equity_delivery.ensemble import DeliveryHorizon
from app.equity_delivery.exit_ladder import LadderBar, LadderState, advance_ladder, validate_add_on
from app.equity_delivery.factor_ledger import (
    FactorOutcome,
    bucket_for_score,
    compute_factor_precision,
    precision_weighted_weights,
)
from app.equity_delivery.paper_proof import JournalTrade, evaluate_paper_proof, journal_summary
from app.equity_delivery.portfolio_risk import (
    OpenRiskPosition,
    PortfolioRiskDecision,
    evaluate_portfolio_risk,
)
from app.equity_delivery.regime import compute_regime
from app.equity_delivery.risk_manager import (
    DeliveryRiskManager,
    calculate_cnc_charges,
    check_sector_exposure,
)
from app.equity_delivery.scanner import EquityDeliveryScanner
from app.equity_delivery.trade_plan import (
    PLAN_ENTERED,
    PLAN_EXPIRED,
    PLAN_INVALIDATED,
    PLAN_TRIGGERED,
    PLAN_WAITING,
    build_trade_plan,
    evaluate_plan_trigger,
)
from app.equity_delivery.universe import EquityCandidate, get_delivery_universe
from app.equity_delivery.universe_tiers import TIER_WATCH_ONLY
from app.indicators.engine import calculate_indicators
from app.intel.service import is_event_risk_active
from app.market_data.ingestion.service import MarketDataService
from app.market_data.quality.scoring import compute_symbol_data_quality
from app.models.equity_delivery import (
    DeliveryFactorOutcome,
    DeliveryPosition,
    DeliverySignal,
    DeliveryTradePlan,
)
from app.models.market import Instrument
from app.models.trading import BrokerOrder
from app.models.user import UserSetting
from app.notifications.service import NotificationService, NotificationType
from app.regimes.classifier import classify_market_regime
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.risk.kill_switch import count_open_baskets, get_or_create_risk_profile, list_open_symbols
from app.risk.state import compute_live_risk_state
from app.strategies.scaling_ladder import resolve_live_ladder_lot_cap

logger = get_logger(__name__)
_SCAN_LOCKS: dict[tuple[int, str, str], asyncio.Lock] = {}
_AUTO_SCAN_COOLDOWN_UNTIL: dict[tuple[int, str, str], float] = {}
_AUTO_SCAN_COOLDOWN_S = 120.0
_SIGNAL_MAX_AGE_HOURS = 12


def _scan_key(user_id: uuid.UUID, horizon: DeliveryHorizon) -> tuple[int, str, str]:
    return (id(asyncio.get_running_loop()), str(user_id), horizon.value)


def _get_scan_lock(user_id: uuid.UUID, horizon: DeliveryHorizon) -> asyncio.Lock:
    key = _scan_key(user_id, horizon)
    lock = _SCAN_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SCAN_LOCKS[key] = lock
    return lock


def _dec(val: float | int | str | Decimal, places: str = "0.01") -> Decimal:
    return Decimal(str(val)).quantize(Decimal(places))


def serialize_signal(sig: DeliverySignal) -> dict[str, Any]:
    return {
        "id": str(sig.id),
        "symbol": sig.symbol,
        "trading_symbol": sig.trading_symbol or f"{sig.symbol}-EQ",
        "exchange": sig.exchange,
        "symbol_token": sig.symbol_token,
        "sector": sig.sector,
        "horizon": sig.horizon,
        "ai_score": float(sig.ai_score),
        "conviction": sig.conviction,
        "data_provenance": sig.data_provenance,
        "factor_breakdown": sig.factor_breakdown or {},
        "ai_thesis": sig.ai_thesis or {},
        "entry_price": float(sig.entry_price),
        "stop_loss": float(sig.stop_loss),
        "target_1": float(sig.target_1),
        "target_2": float(sig.target_2),
        "atr_14": float(sig.atr_14),
        "suggested_qty": sig.suggested_qty,
        "max_risk_amount": float(sig.max_risk_inr),
        "reward_risk_t1": float(sig.reward_risk_t1),
        "reward_risk_t2": float(sig.reward_risk_t2),
        "status": sig.status,
        "rationale": sig.rationale,
        "universe_tier": sig.universe_tier,
        "rs_rank_pct": float(sig.rs_rank_pct) if sig.rs_rank_pct is not None else None,
        "regime_state": sig.regime_state,
        "accumulation_flag": sig.accumulation_flag,
        "actionable": sig.actionable,
        "veto_reasons": sig.veto_reasons or [],
        "plan_id": str(sig.plan_id) if sig.plan_id else None,
        "est_charges_buy": calculate_cnc_charges(sig.suggested_qty, float(sig.entry_price), "BUY"),
        "created_at": sig.created_at.isoformat() if sig.created_at else None,
    }


def serialize_position(pos: DeliveryPosition) -> dict[str, Any]:
    return {
        "id": str(pos.id),
        "signal_id": str(pos.signal_id) if pos.signal_id else None,
        "symbol": pos.symbol,
        "trading_symbol": pos.trading_symbol or f"{pos.symbol}-EQ",
        "exchange": pos.exchange,
        "symbol_token": pos.symbol_token,
        "sector": pos.sector,
        "horizon": pos.horizon,
        "mode": pos.mode,
        "product_type": pos.product_type,
        "initial_qty": pos.initial_qty,
        "qty": pos.qty,
        "avg_price": float(pos.avg_price),
        "current_price": float(pos.current_price),
        "highest_price": float(pos.highest_price),
        "atr_14": float(pos.atr_14),
        "initial_stop_loss": float(pos.initial_stop_loss),
        "stop_loss": float(pos.stop_loss),
        "trailing_sl": float(pos.trailing_sl),
        "target_1": float(pos.target_1),
        "target_2": float(pos.target_2),
        "t1_hit": pos.t1_hit,
        "unrealized_pnl": float(pos.unrealized_pnl),
        "realized_pnl": float(pos.realized_pnl),
        "broker_order_id": pos.broker_order_id,
        "exit_order_id": pos.exit_order_id,
        "exit_reason": pos.exit_reason,
        "status": pos.status,
        "created_at": pos.created_at.isoformat() if pos.created_at else None,
        "closed_at": pos.closed_at.isoformat() if pos.closed_at else None,
        "plan_id": str(pos.plan_id) if pos.plan_id else None,
        "setup_type": pos.setup_type,
        "open_r": (
            round(float((pos.current_price - pos.avg_price) / pos.r_unit), 3)
            if pos.r_unit and pos.r_unit > 0 and pos.status == "OPEN"
            else None
        ),
        "realized_r": float(pos.realized_r) if pos.realized_r is not None else None,
        "mae_pct": float(pos.mae_pct),
        "mfe_pct": float(pos.mfe_pct),
        "ladder": {
            "t1_booked": pos.t1_hit,
            "t2_booked": pos.t2_booked,
            "breakeven_locked": bool(pos.t1_hit and pos.trailing_sl >= pos.avg_price),
            "sessions_held": pos.sessions_held,
            "time_stop_sessions_left": max(
                0, (20 if pos.horizon == "POSITIONAL" else 10) - pos.sessions_held
            ),
        },
    }


def serialize_plan(plan: DeliveryTradePlan, *, live_ltp: float | None = None) -> dict[str, Any]:
    trigger = float(plan.trigger_price)
    distance_pct = None
    if live_ltp is not None and trigger > 0:
        # Negative = LTP below trigger; >= 0 = LTP at/above trigger (matches UI contract).
        distance_pct = round(((live_ltp - trigger) / trigger) * 100.0, 2)
    return {
        "id": str(plan.id),
        "signal_id": str(plan.signal_id) if plan.signal_id else None,
        "symbol": plan.symbol,
        "sector": plan.sector,
        "horizon": plan.horizon,
        "setup_type": plan.setup_type,
        "universe_tier": plan.universe_tier,
        "status": plan.status,
        "trigger_price": trigger,
        "entry_zone_low": float(plan.entry_zone_low),
        "entry_zone_high": float(plan.entry_zone_high),
        "no_chase_price": float(plan.no_chase_price),
        "stop_loss": float(plan.stop_loss),
        "target_1": float(plan.target_1),
        "target_2": float(plan.target_2),
        "suggested_qty": plan.suggested_qty,
        "risk_inr": float(plan.risk_inr),
        "reward_risk_t1": 1.0,
        "reward_risk_t2": 2.0,
        "atr_14": float(plan.atr_14),
        "rs_rank_pct": float(plan.rs_rank_pct) if plan.rs_rank_pct is not None else None,
        "regime_state": plan.regime_state,
        "accumulation_flag": plan.accumulation_flag,
        "actionable": plan.actionable,
        "veto_reasons": plan.veto_reasons or [],
        "valid_until": plan.valid_until.isoformat() if plan.valid_until else None,
        "sessions_waiting": plan.sessions_waiting,
        "position_id": str(plan.position_id) if plan.position_id else None,
        "status_reason": plan.status_reason,
        "created_at": plan.created_at.isoformat() if plan.created_at else None,
        "live_ltp": live_ltp,
        "distance_to_trigger_pct": distance_pct,
    }


class EquityDeliveryService:
    """Coordinates scanning, risk validation, CNC order placement, and trailing SL monitoring."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.broker = broker
        self.market_svc = MarketDataService(broker)
        self.notifier = NotificationService()

    def is_scan_locked(self, user_id: uuid.UUID, horizon: DeliveryHorizon) -> bool:
        return _get_scan_lock(user_id, horizon).locked()

    def should_auto_scan(self, user_id: uuid.UUID, horizon: DeliveryHorizon) -> bool:
        if self.is_scan_locked(user_id, horizon):
            return False
        cooldown_until = _AUTO_SCAN_COOLDOWN_UNTIL.get(_scan_key(user_id, horizon), 0.0)
        return time.monotonic() >= cooldown_until

    async def scan_and_persist(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        custom_watchlist: list[str] | None = None,
        sector_filter: str | None = None,
        min_score: float = 62.0,
        limit: int = 15,
        capital_inr: float = 500_000.0,
        use_nim_ai: bool = True,
    ) -> list[dict[str, Any]]:
        async with _get_scan_lock(user_id, horizon):
            try:
                prefs = await self.get_delivery_settings(user_id, db=db)
                risk_mgr = DeliveryRiskManager(total_delivery_capital=capital_inr)
                scanner = EquityDeliveryScanner(risk_manager=risk_mgr)
                factor_weights = await self._precision_factor_weights(db, user_id, horizon)

                from app.notifications.scanner import external_scan_active

                with external_scan_active():
                    results = await scanner.scan_live(
                        db,
                        self.broker,
                        horizon=horizon,
                        custom_watchlist=custom_watchlist,
                        sector_filter=sector_filter,
                        min_score=min_score,
                        limit=limit,
                        use_nim_ai=use_nim_ai,
                        factor_weights=factor_weights,
                    )

                if not results:
                    # Keep existing PENDING signals / WAITING plans intact if a
                    # scan returned nothing (e.g. transient broker rate limit).
                    logger.warning(
                        "delivery_scan_empty_preserving_existing_plans",
                        user_id=str(user_id),
                        horizon=horizon.value,
                    )
                    return []

                # Expire older PENDING signals and WAITING plans for this
                # user & horizon so the queue stays fresh.
                old_pending = (
                    await db.scalars(
                        select(DeliverySignal).where(
                            DeliverySignal.user_id == user_id,
                            DeliverySignal.horizon == horizon.value,
                            DeliverySignal.status == "PENDING",
                        )
                    )
                ).all()
                for old in old_pending:
                    old.status = "EXPIRED"
                old_plans = (
                    await db.scalars(
                        select(DeliveryTradePlan).where(
                            DeliveryTradePlan.user_id == user_id,
                            DeliveryTradePlan.horizon == horizon.value,
                            DeliveryTradePlan.status == PLAN_WAITING,
                        )
                    )
                ).all()
                for old_plan in old_plans:
                    old_plan.status = PLAN_EXPIRED
                    old_plan.status_reason = "Superseded by a newer scan"

                # Portfolio state for plan sizing (heat/cash/drawdown).
                pf_decision = await self._portfolio_decision(db, user_id=user_id, prefs=prefs)
                available_cash = float(prefs["capital_inr"]) * (pf_decision.cash_reserve_pct / 100.0)
                today_ist = utc_now().astimezone(IST).date()

                created_rows: list[DeliverySignal] = []
                created_plans: list[DeliveryTradePlan] = []
                for res in results:
                    verdict = res.universe_verdict
                    regime = res.regime or compute_regime([])
                    plan_draft = build_trade_plan(
                        symbol=res.score.symbol,
                        sector=res.score.sector,
                        horizon=horizon.value,
                        price=res.price or float(res.risk_plan.entry_price),
                        closes=list(res.closes_tail),
                        highs=list(res.highs_tail),
                        lows=list(res.lows_tail),
                        ema20=res.ema20 or float(res.risk_plan.entry_price),
                        ema50=res.ema50 or float(res.risk_plan.entry_price),
                        atr14=res.atr14 or float(res.risk_plan.atr_14),
                        universe_tier=verdict.tier if verdict else TIER_WATCH_ONLY,
                        universe_vetoes=verdict.veto_reasons if verdict else ("UNIVERSE_UNAVAILABLE",),
                        regime_state=regime.state,
                        regime_allows_longs=regime.allows_new_longs,
                        regime_size_multiplier=regime.size_multiplier,
                        rs_rank_pct=res.rs_rank_pct,
                        accumulation_flag=bool(res.accumulation.flag) if res.accumulation else False,
                        event_blackout_reason=res.event_blackout_reason,
                        ai_score=res.score.ai_score,
                        min_actionable_score=min_score,
                        capital_inr=float(prefs["capital_inr"]),
                        risk_pct=float(prefs["risk_per_trade_pct"]) / 100.0,
                        portfolio_size_multiplier=pf_decision.size_multiplier if pf_decision.allowed else 0.0,
                        available_cash_inr=available_cash,
                        today=today_ist,
                    )
                    plan_row = DeliveryTradePlan(
                        user_id=user_id,
                        symbol=plan_draft.symbol,
                        sector=plan_draft.sector,
                        horizon=plan_draft.horizon,
                        setup_type=plan_draft.setup_type,
                        universe_tier=plan_draft.universe_tier,
                        status=PLAN_WAITING,
                        trigger_price=_dec(plan_draft.trigger_price),
                        entry_zone_low=_dec(plan_draft.entry_zone_low),
                        entry_zone_high=_dec(plan_draft.entry_zone_high),
                        no_chase_price=_dec(plan_draft.no_chase_price),
                        stop_loss=_dec(plan_draft.stop_loss),
                        target_1=_dec(plan_draft.target_1),
                        target_2=_dec(plan_draft.target_2),
                        suggested_qty=plan_draft.suggested_qty,
                        risk_inr=_dec(plan_draft.risk_inr),
                        r_unit=_dec(plan_draft.r_unit),
                        atr_14=_dec(plan_draft.atr_14),
                        rs_rank_pct=_dec(plan_draft.rs_rank_pct, "0.000001")
                        if plan_draft.rs_rank_pct is not None
                        else None,
                        regime_state=plan_draft.regime_state,
                        accumulation_flag=plan_draft.accumulation_flag,
                        actionable=plan_draft.actionable,
                        veto_reasons=list(plan_draft.veto_reasons),
                        valid_until=plan_draft.valid_until,
                        sessions_waiting=0,
                    )
                    db.add(plan_row)
                    created_plans.append(plan_row)

                    row = DeliverySignal(
                        user_id=user_id,
                        symbol=res.score.symbol,
                        trading_symbol=res.trading_symbol or f"{res.score.symbol}-EQ",
                        exchange=res.exchange,
                        symbol_token=res.symbol_token,
                        sector=res.score.sector,
                        horizon=res.score.horizon.value,
                        ai_score=_dec(res.score.ai_score, "0.01"),
                        conviction=res.score.conviction,
                        data_provenance=res.data_provenance,
                        factor_breakdown=res.score.factors.to_dict(),
                        ai_thesis=res.score.ai_thesis,
                        entry_price=_dec(plan_draft.trigger_price),
                        stop_loss=_dec(plan_draft.stop_loss),
                        target_1=_dec(plan_draft.target_1),
                        target_2=_dec(plan_draft.target_2),
                        atr_14=_dec(plan_draft.atr_14),
                        suggested_qty=plan_draft.suggested_qty,
                        max_risk_inr=_dec(plan_draft.risk_inr),
                        reward_risk_t1=_dec(plan_draft.reward_risk_t1, "0.01"),
                        reward_risk_t2=_dec(plan_draft.reward_risk_t2, "0.01"),
                        status="PENDING",
                        rationale=res.score.rationale,
                        universe_tier=plan_draft.universe_tier,
                        rs_rank_pct=_dec(plan_draft.rs_rank_pct, "0.000001")
                        if plan_draft.rs_rank_pct is not None
                        else None,
                        regime_state=plan_draft.regime_state,
                        accumulation_flag=plan_draft.accumulation_flag,
                        actionable=plan_draft.actionable,
                        veto_reasons=list(plan_draft.veto_reasons),
                    )
                    db.add(row)
                    created_rows.append(row)

                await db.flush()
                for row, plan_row in zip(created_rows, created_plans, strict=False):
                    row.plan_id = plan_row.id
                    plan_row.signal_id = row.id
                await db.flush()

                for row in created_rows[:3]:
                    if float(row.ai_score) >= 75.0:
                        await self.notifier.emit(
                            db,
                            user_id=user_id,
                            event_type=NotificationType.NEW_OPPORTUNITY,
                            severity="INFO",
                            title=f"Delivery {row.horizon}: {row.symbol}",
                            message=(
                                f"AI Score {float(row.ai_score):.1f}/100 · Entry ₹{row.entry_price} · "
                                f"SL ₹{row.stop_loss} · T1 ₹{row.target_1} / T2 ₹{row.target_2}"
                            ),
                            dedup_key=f"delivery-scan-{row.id}",
                            payload={"symbol": row.symbol, "horizon": row.horizon, "signal_id": str(row.id)},
                        )

                await db.commit()

                # Immediately subscribe scanned symbols for live ticks
                await self._resolve_live_quotes_for_symbols(db, [r.symbol for r in created_rows])

                # Paper-proof auto-entry: actionable plans enter PAPER when
                # their trigger fires (evaluated now and on every monitor
                # cycle). Live entry remains manual + fully gated.
                if prefs.get("paper_proof_mode") or prefs.get("auto_trade_paper"):
                    with contextlib.suppress(Exception):
                        await self.monitor_plans(db, user_id=user_id)

                return [serialize_signal(r) for r in created_rows]
            except Exception:
                with contextlib.suppress(Exception):
                    await db.rollback()
                raise
            finally:
                _AUTO_SCAN_COOLDOWN_UNTIL[_scan_key(user_id, horizon)] = (
                    time.monotonic() + _AUTO_SCAN_COOLDOWN_S
                )

    async def analyze_symbol_with_agents(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        symbol: str,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        capital_inr: float = 500_000.0,
        use_nim_ai: bool = True,
        refresh_sentiment: bool = False,
    ) -> dict[str, Any]:
        """Run all 7 specialized Equity Delivery AI Agents on any symbol and persist a signal."""
        risk_mgr = DeliveryRiskManager(total_delivery_capital=capital_inr)
        scanner = EquityDeliveryScanner(risk_manager=risk_mgr)
        res = await scanner.analyze_single_symbol(
            db,
            self.broker,
            symbol=symbol,
            horizon=horizon,
            use_nim_ai=use_nim_ai,
            refresh_sentiment=refresh_sentiment,
        )
        # Expire older PENDING signals for this same symbol + horizon
        old_rows = (
            await db.scalars(
                select(DeliverySignal).where(
                    DeliverySignal.user_id == user_id,
                    DeliverySignal.symbol == res.score.symbol,
                    DeliverySignal.horizon == horizon.value,
                    DeliverySignal.status == "PENDING",
                )
            )
        ).all()
        for old in old_rows:
            old.status = "EXPIRED"

        row = DeliverySignal(
            user_id=user_id,
            symbol=res.score.symbol,
            trading_symbol=res.trading_symbol or f"{res.score.symbol}-EQ",
            exchange=res.exchange,
            symbol_token=res.symbol_token,
            sector=res.score.sector,
            horizon=res.score.horizon.value,
            ai_score=_dec(res.score.ai_score, "0.01"),
            conviction=res.score.conviction,
            data_provenance=res.data_provenance,
            factor_breakdown=res.score.factors.to_dict(),
            ai_thesis=res.score.ai_thesis,
            entry_price=_dec(res.risk_plan.entry_price),
            stop_loss=_dec(res.risk_plan.stop_loss),
            target_1=_dec(res.risk_plan.target_1),
            target_2=_dec(res.risk_plan.target_2),
            atr_14=_dec(res.risk_plan.atr_14),
            suggested_qty=res.risk_plan.suggested_qty,
            max_risk_inr=_dec(res.risk_plan.max_risk_amount),
            reward_risk_t1=_dec(res.risk_plan.reward_risk_t1, "0.01"),
            reward_risk_t2=_dec(res.risk_plan.reward_risk_t2, "0.01"),
            status="PENDING",
            rationale=res.score.rationale,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        item = serialize_signal(row)
        live_quotes = await self._resolve_live_quotes_for_symbols(db, [row.symbol])
        q = live_quotes.get(row.symbol.upper())
        item["live_ltp"] = float(q.ltp) if (q is not None and q.ltp > Decimal("0")) else float(row.entry_price)
        return item

    async def _resolve_live_quotes_for_symbols(
        self,
        db: AsyncSession,
        symbols: list[str],
    ) -> dict[str, BrokerQuote]:
        """Resolve fresh quotes via SmartWebSocketV2 cache or batch broker quote, subscribing live tokens."""
        clean = sorted({s.strip().upper().removesuffix("-EQ") for s in symbols if s})
        if not clean:
            return {}
        t_syms = [f"{s}-EQ" for s in clean]
        insts = list(
            (
                await db.scalars(
                    select(Instrument)
                    .where(
                        Instrument.is_active.is_(True),
                        Instrument.instrument_type == "EQ",
                        (
                            func.upper(Instrument.underlying_name).in_(clean)
                            | func.upper(Instrument.trading_symbol).in_(t_syms)
                        ),
                    )
                    .order_by(
                        case((Instrument.exchange == "NSE", 0), (Instrument.exchange == "BSE", 1), else_=2),
                        Instrument.exchange,
                    )
                )
            ).all()
        )
        if not insts:
            return {}
        chosen_by_sym: dict[str, Instrument] = {}
        for inst in insts:
            sym_key = inst.underlying_name.upper()
            if sym_key not in chosen_by_sym:
                chosen_by_sym[sym_key] = inst
        insts = list(chosen_by_sym.values())
        if getattr(self.broker, "adapter_name", "mock") == "angel_one":
            from app.market_data.ingestion.streamer import live_streamer

            await live_streamer.ensure_instruments_subscribed(insts)
        quotes_map: dict[tuple[str, str], BrokerQuote] = {}
        with contextlib.suppress(Exception):
            quotes_map = await self.market_svc._fetch_quotes_map(insts)
        by_sym: dict[str, BrokerQuote] = {}
        for inst in insts:
            q = quotes_map.get((inst.exchange, inst.token))
            if q is not None and q.ltp > Decimal("0"):
                by_sym[inst.underlying_name.upper()] = q
        return by_sym

    async def _expire_stale_pending_signals(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        horizon: DeliveryHorizon | None = None,
    ) -> int:
        """Expire stale PENDING signals from prior IST trading dates or older than 12h."""
        now_utc = utc_now()
        today_ist = now_utc.astimezone(IST).date()
        cutoff_utc = now_utc - timedelta(hours=_SIGNAL_MAX_AGE_HOURS)
        stmt = select(DeliverySignal).where(
            DeliverySignal.user_id == user_id,
            DeliverySignal.status == "PENDING",
        )
        if horizon is not None:
            stmt = stmt.where(DeliverySignal.horizon == horizon.value)
        pending_rows = (await db.scalars(stmt)).all()
        expired_count = 0
        for row in pending_rows:
            if row.created_at is None:
                continue
            created_utc = to_utc(row.created_at)
            if created_utc.astimezone(IST).date() < today_ist or created_utc < cutoff_utc:
                row.status = "EXPIRED"
                expired_count += 1
        if expired_count > 0:
            async with acquire_sqlite_write_lock(db):
                await db.commit()
        return expired_count

    async def list_signals(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        horizon: DeliveryHorizon | None = None,
        sector: str | None = None,
        min_score: float = 0.0,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        norm_status = status.strip().upper() if status else "PENDING"
        if norm_status == "PENDING":
            await self._expire_stale_pending_signals(db, user_id=user_id, horizon=horizon)

        stmt = select(DeliverySignal).where(DeliverySignal.user_id == user_id)
        if horizon is not None:
            stmt = stmt.where(DeliverySignal.horizon == horizon.value)
        if sector:
            stmt = stmt.where(DeliverySignal.sector == sector)
        if norm_status == "ALL":
            stmt = stmt.where(DeliverySignal.status != "EXPIRED")
        else:
            stmt = stmt.where(DeliverySignal.status == norm_status)
        stmt = stmt.order_by(desc(DeliverySignal.ai_score), desc(DeliverySignal.created_at)).limit(100)
        rows = [r for r in (await db.scalars(stmt)).all() if float(r.ai_score) >= min_score]
        live_quotes = await self._resolve_live_quotes_for_symbols(db, [r.symbol for r in rows])

        out: list[dict[str, Any]] = []
        for r in rows:
            item = serialize_signal(r)
            q = live_quotes.get(r.symbol.upper())
            if q is not None and q.ltp > Decimal("0"):
                item["live_ltp"] = float(q.ltp)
                if q.prev_close and q.prev_close > Decimal("0"):
                    item["live_change_pct"] = round(float((q.ltp - q.prev_close) / q.prev_close * Decimal("100")), 2)
                else:
                    item["live_change_pct"] = None
            else:
                item["live_ltp"] = float(r.entry_price)
                item["live_change_pct"] = None
            out.append(item)
        return out

    async def approve_signal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        signal_id: uuid.UUID,
        mode: str = "PAPER",
        qty_override: int | None = None,
        bypass_sector_cap: bool = False,
    ) -> dict[str, Any]:
        sig = await db.scalar(
            select(DeliverySignal).where(DeliverySignal.id == signal_id, DeliverySignal.user_id == user_id)
        )
        if sig is None:
            raise NotFoundError("DeliverySignal", str(signal_id))
        if sig.status != "PENDING":
            raise ConflictError(f"Delivery signal already {sig.status}")

        # M-29/M-31: expire stale signals inside approval (not only on list).
        _now_utc = utc_now()
        _created_utc = to_utc(sig.created_at) if sig.created_at is not None else None
        if _created_utc is not None and (
            _created_utc.astimezone(IST).date() < _now_utc.astimezone(IST).date()
            or _created_utc < _now_utc - timedelta(hours=_SIGNAL_MAX_AGE_HOURS)
        ):
            sig.status = "EXPIRED"
            await db.commit()
            raise SafetyViolationError(
                "Delivery signal has expired; regenerate signals before approving",
                code="SIGNAL_EXPIRED",
            )

        profile = await get_or_create_risk_profile(db, user_id)
        if profile.kill_switch_active:
            raise AuthorizationError("Global kill switch is active — new Equity Delivery orders are blocked")

        open_positions = (
            await db.scalars(
                select(DeliveryPosition).where(
                    DeliveryPosition.user_id == user_id,
                    DeliveryPosition.status.in_(["OPEN", "PENDING_FILL", "EXIT_PENDING"]),
                )
            )
        ).all()
        if len(open_positions) >= profile.max_simultaneous_positions:
            raise ValidationError("Maximum open Equity Delivery positions reached")

        qty = int(sig.suggested_qty)
        if qty_override is not None:
            qty = min(int(qty_override), int(sig.suggested_qty))
        if qty < 1:
            raise ValidationError("Order quantity must be >= 1")

        norm_mode = mode.upper()
        settings = get_settings()
        live_equity_for_exposure: float | None = None

        if norm_mode == "LIVE":
            if (
                not settings.equity_delivery_live_enabled
                or settings.trading_mode != TradingMode.LIVE_APPROVAL_REQUIRED
                or not settings.live_execution_enabled
            ):
                raise AuthorizationError(
                    "Live CNC execution is disabled. Enable EQUITY_DELIVERY_LIVE_ENABLED, "
                    "LIVE_APPROVAL_REQUIRED & live execution in Settings, or use Paper Mode."
                )
            comp_ok, comp_blockers, _ = await evaluate_live_compliance_gate(db, user_id, settings)
            if not comp_ok:
                raise SafetyViolationError(
                    "Live CNC compliance gate failed: " + "; ".join(comp_blockers),
                    details={"blockers": comp_blockers},
                )
            # M-29: explicit market-open check for live CNC entries.
            if not get_nse_market_status().is_open:
                raise SafetyViolationError(
                    "Live CNC approval requires an open NSE market session",
                    code="MARKET_CLOSED",
                )
            # M-29: CNC live obeys the same scaling-ladder/shadow-proof
            # gate as F&O live (strategy code EQUITY_DELIVERY_CNC).
            await resolve_live_ladder_lot_cap(
                db, strategy_code="EQUITY_DELIVERY_CNC", user_id=user_id, requested_lots=1
            )

            inst = await self.market_svc.get_instrument(db, sig.symbol)
            trading_symbol = inst.trading_symbol
            symbol_token = inst.token
            exchange = inst.exchange
            quote = await self.broker.get_quote(exchange, symbol_token, trading_symbol)
            now = utc_now()
            age_ms = max(0, int((now - quote.quote_ts_utc).total_seconds() * 1000))
            if (
                quote.ltp <= Decimal("0")
                or age_ms > settings.market_data_stale_ms
                or quote.provenance.value == "STALE"
            ):
                raise SafetyViolationError(
                    f"Stale or invalid quote for {trading_symbol} "
                    f"(age_ms={age_ms}, provenance={quote.provenance.value})"
                )
            fill_price = quote.ltp

            # M-31: never chase a price that has drifted from the analysed
            # entry; stale SL/target geometry must not execute.
            if sig.entry_price and sig.entry_price > Decimal("0"):
                drift_pct = abs(fill_price - sig.entry_price) / sig.entry_price * Decimal("100")
                if drift_pct > Decimal("2.00"):
                    sig.status = "EXPIRED"
                    await db.commit()
                    raise SafetyViolationError(
                        f"Price drift {drift_pct:.2f}% from signal entry ₹{sig.entry_price} "
                        f"to ₹{fill_price} exceeds 2% tolerance; signal expired",
                        code="SIGNAL_PRICE_DRIFT",
                    )

            live_state = await compute_live_risk_state(
                db,
                broker=self.broker,
                user_id=user_id,
                execution_mode=TradingMode.LIVE_APPROVAL_REQUIRED.value,
                profile=profile,
            )
            margin_est = await self.broker.get_margin(
                [
                    MarginLegRequest(
                        exchange=exchange,
                        token=symbol_token,
                        trading_symbol=trading_symbol,
                        side="BUY",
                        quantity=1,
                        price=fill_price,
                        product_type="DELIVERY",
                    )
                ]
            )
            open_fno = await count_open_baskets(
                db,
                user_id=user_id,
                execution_mode=TradingMode.LIVE_APPROVAL_REQUIRED.value,
            )
            open_syms = await list_open_symbols(
                db,
                user_id=user_id,
                execution_mode=TradingMode.LIVE_APPROVAL_REQUIRED.value,
            )
            for p in open_positions:
                if p.symbol not in open_syms:
                    open_syms.append(p.symbol)

            dq_cnc = await compute_symbol_data_quality(
                db,
                instrument=inst,
                symbol=trading_symbol,
                quote=quote,
                max_stale_ms=settings.market_data_stale_ms,
                max_spread_pct=profile.max_bid_ask_spread_pct,
            )
            cnc_event_active, _ = await is_event_risk_active(db, underlying_name=sig.symbol)

            risk_out = DeterministicRiskEngine().evaluate(
                profile,
                RiskEvaluationInput(
                    user_id=user_id,
                    execution_mode=TradingMode.LIVE_APPROVAL_REQUIRED.value,
                    underlying_name=sig.symbol,
                    trading_symbol=trading_symbol,
                    instrument_active=inst.is_active,
                    is_eligible_fno=inst.is_eligible_fno,
                    expiry_date=to_ist(now).date(),
                    lot_size=1,
                    freeze_quantity=inst.freeze_quantity,
                    side="BUY",
                    is_defined_risk=True,
                    is_multi_leg=False,
                    entry_price=fill_price,
                    stop_loss_price=sig.stop_loss,
                    target_price=sig.target_1,
                    bid_price=quote.bid_price,
                    ask_price=quote.ask_price,
                    live_ltp=quote.ltp,
                    quote_ts_utc=quote.quote_ts_utc,
                    quote_provenance=quote.provenance.value,
                    available_funds_inr=live_state.available_funds_inr,
                    broker_equity_inr=live_state.broker_equity_inr,
                    required_margin_per_lot_inr=margin_est.total_margin_inr,
                    margin_is_estimated=margin_est.is_estimated,
                    estimated_charges_per_lot_inr=Decimal("2.00"),
                    today_realized_pnl_inr=live_state.today_realized_pnl_inr,
                    today_unrealized_pnl_inr=live_state.today_unrealized_pnl_inr,
                    weekly_realized_pnl_inr=live_state.weekly_realized_pnl_inr,
                    open_positions_count=open_fno + len(open_positions),
                    open_exposure_inr=live_state.open_exposure_inr,
                    open_remaining_max_loss_inr=live_state.open_remaining_max_loss_inr,
                    open_symbols=open_syms,
                    consecutive_losses=live_state.consecutive_losses,
                    daily_lockout=live_state.daily_lockout,
                    weekly_lockout=live_state.weekly_lockout,
                    broker_healthy=live_state.broker_healthy,
                    compliance_gate_passed=True,
                    event_risk_active=cnc_event_active,
                    data_quality_score=dq_cnc.overall_score,
                    data_quality_issues=dq_cnc.issues,
                    require_data_quality_score=True,
                    is_equity_cash=True,
                    trading_style="SWING",
                    now_utc=now,
                ),
            )
            if not risk_out.passed:
                raise SafetyViolationError(
                    "Live CNC risk engine rejected order: " + "; ".join(risk_out.failed_rules),
                    details={"failed_rules": risk_out.failed_rules, "checks": risk_out.check_results},
                )
            qty = min(qty, int(risk_out.computed_quantity))
            if qty < 1:
                raise SafetyViolationError("Risk-adjusted CNC quantity < 1")
            live_equity_for_exposure = float(live_state.broker_equity_inr)
        else:
            # Resolve NSE EQ instrument & fresh fill price in paper mode
            trading_symbol = sig.trading_symbol or f"{sig.symbol}-EQ"
            symbol_token = sig.symbol_token
            exchange = sig.exchange or "NSE"
            fill_price = sig.entry_price

            with contextlib.suppress(Exception):
                inst = await self.market_svc.get_instrument(db, sig.symbol)
                trading_symbol = inst.trading_symbol
                symbol_token = inst.token
                exchange = inst.exchange
                quote = await self.broker.get_quote(exchange, symbol_token, trading_symbol)
                if quote.ltp > Decimal("0"):
                    fill_price = quote.ltp

        prefs = await self.get_delivery_settings(user_id, db=db)
        exposure_capital = (
            live_equity_for_exposure if live_equity_for_exposure is not None else float(prefs["capital_inr"])
        )
        exposure = check_sector_exposure(
            proposed_value=float(fill_price) * qty,
            sector=sig.sector,
            open_positions=[
                {"sector": p.sector, "avg_price": float(p.avg_price), "qty": max(p.qty, p.initial_qty)}
                for p in open_positions
            ],
            total_capital_inr=exposure_capital,
            max_sector_pct=float(prefs["max_sector_pct"]),
            max_deployed_pct=float(prefs["max_deployed_pct"]),
        )
        if not exposure["allowed"] and (norm_mode == "LIVE" or not bypass_sector_cap):
            if exposure["sector_breached"]:
                raise ValidationError(
                    f"Sector cap exceeded for {sig.sector}: projected {exposure['projected_sector_pct']}% > "
                    f"limit {exposure['max_sector_pct']}%. Reduce qty or raise Max Sector % in settings."
                )
            raise ValidationError(
                f"Portfolio deployment cap exceeded: projected {exposure['projected_deployed_pct']}% > "
                f"limit {exposure['max_deployed_pct']}%."
            )

        # Layer 4 portfolio guardrails: heat, risk-weighted sector cap,
        # position count, cash reserve, drawdown ladder.
        pf_decision = await self._portfolio_decision(
            db,
            user_id=user_id,
            prefs=prefs,
            proposed_sector=sig.sector,
            proposed_risk_inr=float(fill_price - sig.stop_loss) * qty
            if fill_price > sig.stop_loss
            else 0.0,
            proposed_value_inr=float(fill_price) * qty,
        )
        if not pf_decision.allowed:
            raise ValidationError(
                "Portfolio risk gate blocked entry: " + "; ".join(pf_decision.reasons)
            )

        # Plan discipline: a linked plan's no-chase cap binds manual approvals.
        linked_plan: DeliveryTradePlan | None = None
        eff_stop = sig.stop_loss
        eff_target_1 = sig.target_1
        eff_target_2 = sig.target_2
        eff_setup_type = ""
        if sig.plan_id:
            linked_plan = await db.get(DeliveryTradePlan, sig.plan_id)
            if linked_plan is not None:
                if fill_price > linked_plan.no_chase_price:
                    raise SafetyViolationError(
                        f"Price ₹{fill_price} beyond plan no-chase cap ₹{linked_plan.no_chase_price}; "
                        "wait for a fresh plan instead of chasing",
                        code="PLAN_NO_CHASE",
                    )
                plan_r = (
                    linked_plan.r_unit
                    if linked_plan.r_unit > 0
                    else (linked_plan.trigger_price - linked_plan.stop_loss)
                )
                if fill_price <= linked_plan.stop_loss:
                    if norm_mode == "LIVE":
                        raise SafetyViolationError(
                            f"Price ₹{fill_price} at/below plan stop ₹{linked_plan.stop_loss}; "
                            "plan structure is broken",
                            code="PLAN_STRUCTURE_BROKEN",
                        )
                    # Paper anticipation entry: R-defined stop from the fill;
                    # labelled so journal evidence stays separable.
                    eff_stop = (fill_price - plan_r).quantize(Decimal("0.01"))
                    eff_setup_type = f"{linked_plan.setup_type}_ANTICIPATION"
                elif fill_price < linked_plan.trigger_price:
                    if (fill_price - linked_plan.stop_loss) < plan_r * Decimal("0.5"):
                        raise SafetyViolationError(
                            "Price too close to plan stop for a coherent R multiple; wait for the trigger",
                            code="PLAN_TOO_CLOSE_TO_STOP",
                        )
                    eff_stop = linked_plan.stop_loss
                    eff_setup_type = f"{linked_plan.setup_type}_ANTICIPATION"
                else:
                    eff_stop = linked_plan.stop_loss
                    eff_setup_type = linked_plan.setup_type
                eff_r = fill_price - eff_stop
                eff_target_1 = (fill_price + eff_r).quantize(Decimal("0.01"))
                eff_target_2 = (fill_price + 2 * eff_r).quantize(Decimal("0.01"))

        idemp_key = f"del-buy-{sig.id}"
        order_tag = f"DEL_{sig.id.hex[:6]}_{sig.symbol}"[:20]

        if norm_mode == "LIVE":
            cas = await db.execute(
                update(DeliverySignal)
                .where(
                    DeliverySignal.id == sig.id,
                    DeliverySignal.user_id == user_id,
                    DeliverySignal.status == "PENDING",
                )
                .values(status="APPROVED")
            )
            if (cast("CursorResult[Any]", cas).rowcount or 0) == 0:
                raise ConflictError("Delivery signal already processed")

            raw_limit = (fill_price * Decimal("1.005") / Decimal("0.05")).quantize(Decimal("1")) * Decimal("0.05")
            limit_px = raw_limit.quantize(Decimal("0.01"))
            broker_order = BrokerOrder(
                user_id=user_id,
                idempotency_key=idemp_key,
                broker_name=getattr(self.broker, "adapter_name", "angel_one"),
                broker_order_id=None,
                order_tag=order_tag,
                order_purpose="ENTRY",
                exchange=exchange,
                trading_symbol=trading_symbol,
                symbol_token=symbol_token,
                side="BUY",
                order_type="LIMIT",
                product_type="DELIVERY",
                limit_price=limit_px,
                quantity=qty,
                filled_quantity=0,
                average_fill_price=None,
                status="PENDING_SUBMIT",
            )
            pos = DeliveryPosition(
                user_id=user_id,
                signal_id=sig.id,
                symbol=sig.symbol,
                trading_symbol=trading_symbol,
                exchange=exchange,
                symbol_token=symbol_token,
                sector=sig.sector,
                horizon=sig.horizon,
                mode=norm_mode,
                product_type="DELIVERY",
                initial_qty=qty,
                qty=0,
                avg_price=fill_price,
                current_price=fill_price,
                highest_price=fill_price,
                atr_14=sig.atr_14,
                initial_stop_loss=eff_stop,
                stop_loss=eff_stop,
                trailing_sl=eff_stop,
                target_1=eff_target_1,
                target_2=eff_target_2,
                t1_hit=False,
                unrealized_pnl=Decimal("0.00"),
                realized_pnl=Decimal("0.00"),
                broker_order_id=idemp_key,
                status="PENDING_FILL",
                plan_id=linked_plan.id if linked_plan else None,
                setup_type=eff_setup_type,
                r_unit=(fill_price - eff_stop) if fill_price > eff_stop else Decimal("0.00"),
                plan_entry_price=sig.entry_price,
                total_charges_inr=_dec(calculate_cnc_charges(qty, float(fill_price), "BUY")["total_charges"]),
            )
            db.add(broker_order)
            db.add(pos)
            await db.flush()
            # Persist PENDING_SUBMIT + PENDING_FILL BEFORE calling broker API
            await db.commit()

            req = BrokerOrderRequest(
                exchange=exchange,
                trading_symbol=trading_symbol,
                symbol_token=symbol_token,
                side="BUY",
                order_type="LIMIT",
                product_type="DELIVERY",
                variety="NORMAL",
                duration="DAY",
                quantity=qty,
                price=limit_px,
                trigger_price=Decimal("0.00"),
                order_tag=order_tag,
                idempotency_key=idemp_key,
            )
            try:
                res: BrokerOrderResult = await self.broker.place_order(req)
            except (BrokerError, Exception) as exc:
                broker_order.status = "UNCERTAIN_RECONCILE"
                broker_order.rejection_reason = str(exc)
                await db.commit()
                raise BrokerError(f"CNC live order submission error (reconcile required): {exc}") from exc

            if res.uncertain:
                broker_order.status = "UNCERTAIN_RECONCILE"
                broker_order.broker_order_id = res.broker_order_id
                broker_order.rejection_reason = res.message
                broker_order.raw_response = res.raw_response
                await db.commit()
                raise BrokerError(f"CNC live order status uncertain: {res.message}")

            if not res.accepted:
                broker_order.status = "REJECTED"
                broker_order.broker_order_id = res.broker_order_id
                broker_order.rejection_reason = res.message
                broker_order.raw_response = res.raw_response
                pos.status = "REJECTED"
                await db.commit()
                raise ValidationError(f"Broker rejected CNC order: {res.message}")

            broker_order_id = res.broker_order_id or idemp_key
            broker_order.broker_order_id = broker_order_id
            # Never fabricate fills synchronously — wait for order-book reconciliation
            broker_order.filled_quantity = 0
            broker_order.average_fill_price = None
            broker_order.status = "PENDING_FILL"
            broker_order.raw_response = res.raw_response
            pos.broker_order_id = broker_order_id
            pos.status = "PENDING_FILL"
        else:
            broker_order_id = f"PAPER-CNC-{uuid.uuid4().hex[:8].upper()}"
            sig.status = "APPROVED"
            pos = DeliveryPosition(
                user_id=user_id,
                signal_id=sig.id,
                symbol=sig.symbol,
                trading_symbol=trading_symbol,
                exchange=exchange,
                symbol_token=symbol_token,
                sector=sig.sector,
                horizon=sig.horizon,
                mode=norm_mode,
                product_type="DELIVERY",
                initial_qty=qty,
                qty=qty,
                avg_price=fill_price,
                current_price=fill_price,
                highest_price=fill_price,
                atr_14=sig.atr_14,
                initial_stop_loss=eff_stop,
                stop_loss=eff_stop,
                trailing_sl=eff_stop,
                target_1=eff_target_1,
                target_2=eff_target_2,
                t1_hit=False,
                unrealized_pnl=Decimal("0.00"),
                realized_pnl=Decimal("0.00"),
                broker_order_id=broker_order_id,
                status="OPEN",
                plan_id=linked_plan.id if linked_plan else None,
                setup_type=eff_setup_type,
                r_unit=(fill_price - eff_stop) if fill_price > eff_stop else Decimal("0.00"),
                plan_entry_price=sig.entry_price,
                total_charges_inr=_dec(calculate_cnc_charges(qty, float(fill_price), "BUY")["total_charges"]),
            )
            db.add(pos)
            await db.flush()

        if linked_plan is not None:
            linked_plan.status = PLAN_ENTERED
            linked_plan.position_id = pos.id
            linked_plan.status_reason = f"Entered ({norm_mode})"
        await record_audit_log(
            db,
            actor_user_id=user_id,
            action="EQUITY_DELIVERY_APPROVED",
            resource_type="DeliveryPosition",
            resource_id=str(pos.id),
            details={"symbol": pos.symbol, "mode": norm_mode, "qty": qty, "product_type": "DELIVERY"},
        )
        await self.notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.ORDER_ACCEPTED,
            severity="INFO",
            title=f"CNC Delivery Entry: {pos.symbol}",
            message=f"{norm_mode} BUY {qty} {pos.trading_symbol} @ ₹{fill_price} · SL ₹{pos.stop_loss}",
            dedup_key=f"delivery-entry-{pos.id}",
        )
        await db.commit()
        return serialize_position(pos)

    async def reject_signal(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        signal_id: uuid.UUID,
    ) -> dict[str, Any]:
        sig = await db.scalar(
            select(DeliverySignal).where(DeliverySignal.id == signal_id, DeliverySignal.user_id == user_id)
        )
        if sig is None:
            raise NotFoundError("DeliverySignal", str(signal_id))
        sig.status = "REJECTED"
        await db.commit()
        return {"status": "REJECTED", "id": str(sig.id)}

    async def list_positions(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        stmt = select(DeliveryPosition).where(DeliveryPosition.user_id == user_id)
        if status:
            stmt = stmt.where(DeliveryPosition.status == status.upper())
        stmt = stmt.order_by(desc(DeliveryPosition.created_at)).limit(100)
        rows = (await db.scalars(stmt)).all()
        open_syms = [r.symbol for r in rows if r.status == "OPEN"]
        live_quotes = await self._resolve_live_quotes_for_symbols(db, open_syms)
        out: list[dict[str, Any]] = []
        for r in rows:
            item = serialize_position(r)
            if r.status == "OPEN":
                q = live_quotes.get(r.symbol.upper())
                if q is not None and q.ltp > Decimal("0"):
                    item["current_price"] = float(q.ltp)
                    item["unrealized_pnl"] = float(
                        ((q.ltp - r.avg_price) * Decimal(r.qty)).quantize(Decimal("0.01"))
                    )
            out.append(item)
        return out

    async def exit_position(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        position_id: uuid.UUID,
        reason: str = "MANUAL_EXIT",
    ) -> dict[str, Any]:
        async with acquire_position_lock(user_id, position_id) as acquired:
            if not acquired:
                raise ConflictError("Delivery position exit already in progress")
            pos = await db.scalar(
                select(DeliveryPosition).where(
                    DeliveryPosition.id == position_id,
                    DeliveryPosition.user_id == user_id,
                )
            )
            if pos is None:
                raise NotFoundError("DeliveryPosition", str(position_id))
            if pos.status != "OPEN":
                raise ConflictError("Delivery position already closed or exit pending")

            exit_price = pos.current_price
            with contextlib.suppress(Exception):
                if pos.symbol_token:
                    q = await self.broker.get_quote(pos.exchange, pos.symbol_token, pos.trading_symbol)
                    if q.ltp > Decimal("0"):
                        exit_price = q.ltp

            if pos.mode == "LIVE":
                cas = await db.execute(
                    update(DeliveryPosition)
                    .where(
                        DeliveryPosition.id == pos.id,
                        DeliveryPosition.user_id == user_id,
                        DeliveryPosition.status == "OPEN",
                    )
                    .values(status="EXIT_PENDING", exit_reason=reason)
                )
                if (cast("CursorResult[Any]", cas).rowcount or 0) == 0:
                    raise ConflictError("Delivery position already closed or exit pending")
                exit_order_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=exit_price)
                pos.exit_order_id = exit_order_id
                pos.exit_reason = reason
                pos.status = "EXIT_PENDING"
            else:
                exit_order_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=exit_price)
                sell_charges = calculate_cnc_charges(pos.qty, float(exit_price), "SELL")["total_charges"]
                pos.total_charges_inr = (pos.total_charges_inr + _dec(sell_charges)).quantize(Decimal("0.01"))
                pnl_chunk = ((exit_price - pos.avg_price) * Decimal(pos.qty)).quantize(Decimal("0.01"))
                pos.current_price = exit_price
                pos.realized_pnl = (pos.realized_pnl + pnl_chunk).quantize(Decimal("0.01"))
                pos.unrealized_pnl = Decimal("0.00")
                pos.exit_order_id = exit_order_id
                pos.exit_reason = reason
                pos.status = "CLOSED"
                pos.closed_at = utc_now()
                await self._finalize_closed_position(db, pos)

            await record_audit_log(
                db,
                actor_user_id=user_id,
                action="EQUITY_DELIVERY_EXIT",
                resource_type="DeliveryPosition",
                resource_id=str(pos.id),
                details={
                    "symbol": pos.symbol,
                    "reason": reason,
                    "status": pos.status,
                    "realized_pnl": str(pos.realized_pnl),
                },
            )
            await db.commit()
            return serialize_position(pos)

    async def monitor_open_positions(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
    ) -> dict[str, Any]:
        """Update MTM, process T1 partial booking, ratchet Trailing SL, and exit on SL/T2."""
        positions = (
            await db.scalars(
                select(DeliveryPosition).where(
                    DeliveryPosition.user_id == user_id,
                    DeliveryPosition.status == "OPEN",
                )
            )
        ).all()
        if not positions:
            plan_summary: dict[str, Any] = {}
            try:
                plan_summary = await self.monitor_plans(db, user_id=user_id)
            except Exception as exc:
                logger.warning(
                    "delivery_monitor_plans_failed",
                    user_id=str(user_id),
                    error=str(exc) or type(exc).__name__,
                )
            return {"checked": 0, "updated": 0, "closed": [], "mtm_updates": [], "plans": plan_summary}

        updated = 0
        closed: list[dict[str, Any]] = []
        mtm_updates: list[dict[str, Any]] = []
        live_quotes = await self._resolve_live_quotes_for_symbols(db, [p.symbol for p in positions])

        # Capture ids up front: a rollback expires ORM objects, and lazy
        # attribute access afterwards would raise MissingGreenlet.
        position_ids = [p.id for p in positions]
        for position_id in position_ids:
            # M-33: one position's broker failure must not abort the cycle.
            pos = await db.get(DeliveryPosition, position_id)
            if pos is None or pos.status != "OPEN":
                continue
            pos_symbol = pos.symbol
            try:
                updated += await self._monitor_one_delivery_position(
                    db, pos, live_quotes, user_id=user_id, closed=closed, mtm_updates=mtm_updates
                )
            except Exception as exc:
                await db.rollback()
                logger.warning(
                    "delivery_monitor_position_failed",
                    position_id=str(position_id),
                    symbol=pos_symbol,
                    error=str(exc),
                )
                with contextlib.suppress(Exception):
                    await self.notifier.emit(
                        db,
                        user_id=user_id,
                        event_type=NotificationType.RISK_ALERT,
                        severity="CRITICAL",
                        title=f"Delivery Monitor Error: {pos_symbol}",
                        message=f"Monitor failed for {pos_symbol}: {exc}. Position left untouched this cycle.",
                        dedup_key=f"delivery-monitor-error-{position_id}-{utc_now().astimezone(IST).date().isoformat()}",
                    )
                    await db.commit()
            continue

        await db.commit()
        # Plan triggers are evaluated on the same monitor cycle.
        plan_summary = {}
        try:
            plan_summary = await self.monitor_plans(db, user_id=user_id)
        except Exception as exc:
            logger.warning(
                "delivery_monitor_plans_failed",
                user_id=str(user_id),
                error=str(exc) or type(exc).__name__,
            )
        return {
            "checked": len(positions),
            "updated": updated,
            "closed": closed,
            "mtm_updates": mtm_updates,
            "plans": plan_summary,
        }

    async def _monitor_one_delivery_position(
        self,
        db: AsyncSession,
        pos: DeliveryPosition,
        live_quotes: dict[str, BrokerQuote],
        *,
        user_id: uuid.UUID,
        closed: list[dict[str, Any]],
        mtm_updates: list[dict[str, Any]],
    ) -> int:
        """Monitor one CNC position; returns 1 when it was updated."""
        settings = get_settings()
        ltp = pos.current_price
        q = live_quotes.get(pos.symbol.upper())
        quote_fresh = False
        if q is not None and q.ltp > Decimal("0"):
            q_age_ms = max(0, int((utc_now() - to_utc(q.quote_ts_utc)).total_seconds() * 1000))
            if q_age_ms <= settings.market_data_stale_ms and q.provenance.value != "STALE":
                ltp = q.ltp
                quote_fresh = True
        if not quote_fresh:
            tok = pos.symbol_token
            t_sym = pos.trading_symbol or f"{pos.symbol}-EQ"
            if not tok:
                inst = await self.market_svc.get_instrument(db, pos.symbol)
                tok = inst.token
                t_sym = inst.trading_symbol
            direct_q = await self.broker.get_quote(pos.exchange, tok, t_sym)
            dq_age_ms = max(0, int((utc_now() - to_utc(direct_q.quote_ts_utc)).total_seconds() * 1000))
            if (
                direct_q.ltp > Decimal("0")
                and dq_age_ms <= settings.market_data_stale_ms
                and direct_q.provenance.value != "STALE"
            ):
                ltp = direct_q.ltp
                quote_fresh = True
        if not quote_fresh:
            # M-32: never evaluate SL/T1/T2 on a stale last-known price.
            logger.warning("delivery_monitor_stale_quote", position_id=str(pos.id), symbol=pos.symbol)
            await self.notifier.emit(
                db,
                user_id=user_id,
                event_type=NotificationType.RISK_ALERT,
                severity="WARNING",
                title=f"Delivery Quote Stale: {pos.symbol}",
                message=f"No fresh quote for {pos.symbol}; SL/target evaluation skipped this cycle.",
                dedup_key=f"delivery-stale-quote-{pos.id}-{utc_now().astimezone(IST).date().isoformat()}",
            )
            await db.commit()
            return 0

        pos.current_price = ltp
        if ltp > pos.highest_price:
            pos.highest_price = ltp

        # --- R-multiple exit ladder (shared with the walk-forward backtester) ---
        today_str = utc_now().astimezone(IST).date().isoformat()
        new_session = pos.last_session_date != today_str
        if new_session:
            pos.sessions_held = int(pos.sessions_held or 0) + 1
            pos.last_session_date = today_str

        entry_px = float(pos.avg_price)
        r_unit = (
            float(pos.r_unit)
            if pos.r_unit and pos.r_unit > 0
            else max(0.05, entry_px - float(pos.initial_stop_loss))
        )
        # Gap-through-stop is judged on the session open only on the first
        # evaluation of a session; later evaluations use the live price as
        # the bar open so a recovered price is not exited at a stale open.
        day_open = float(q.open_price) if (new_session and q is not None and q.open_price) else float(ltp)
        day_high = float(q.high_price) if (q is not None and q.high_price) else float(ltp)
        day_low = float(q.low_price) if (q is not None and q.low_price) else float(ltp)
        day_high = max(day_high, float(ltp))
        day_low = min(day_low, float(ltp))
        if entry_px > 0:
            pos.mae_pct = _dec(min(float(pos.mae_pct), ((day_low - entry_px) / entry_px) * 100.0), "0.000001")
            pos.mfe_pct = _dec(max(float(pos.mfe_pct), ((day_high - entry_px) / entry_px) * 100.0), "0.000001")

        ladder = LadderState(
            entry_price=entry_px,
            initial_stop=float(pos.initial_stop_loss),
            qty_initial=int(pos.initial_qty),
            atr=float(pos.atr_14),
            stop=float(pos.trailing_sl),
            qty_open=int(pos.qty),
            t1_booked=bool(pos.t1_hit),
            t2_booked=bool(pos.t2_booked),
            sessions_held=int(pos.sessions_held or 0),
            highest_price=float(pos.highest_price),
            lowest_price=entry_px * (1.0 + float(pos.mae_pct) / 100.0) if entry_px > 0 else entry_px,
            time_stop_sessions=20 if pos.horizon == "POSITIONAL" else 10,
            max_sessions=55 if pos.horizon == "POSITIONAL" else 15,
        )
        # Keep ladder R consistent with the stored plan geometry.
        ladder.initial_stop = round(entry_px - r_unit, 2)
        actions = advance_ladder(
            ladder,
            LadderBar(open=day_open, high=day_high, low=day_low, close=float(ltp)),
            count_session=False,  # sessions counted above via IST date change
        )

        for act in actions:
            if act.kind == "STOP_MOVED" and act.new_stop is not None:
                pos.trailing_sl = _dec(act.new_stop)
                pos.stop_loss = _dec(act.new_stop)
            elif act.kind == "PARTIAL_EXIT":
                booked = await self._execute_ladder_partial(
                    db, pos, qty=act.qty, price=_dec(act.price), reason=act.reason, user_id=user_id
                )
                if not booked:
                    return 0
            elif act.kind == "FULL_EXIT":
                await self._execute_ladder_full_exit(
                    db, pos, price=_dec(act.price), reason=act.reason, user_id=user_id, closed=closed
                )
                return 1

        pos.trailing_sl = _dec(ladder.stop)
        pos.unrealized_pnl = ((ltp - pos.avg_price) * Decimal(pos.qty)).quantize(Decimal("0.01"))
        mtm_updates.append(
            {
                "id": str(pos.id),
                "symbol": pos.symbol,
                "current_price": float(pos.current_price),
                "highest_price": float(pos.highest_price),
                "trailing_sl": float(pos.trailing_sl),
                "unrealized_pnl": float(pos.unrealized_pnl),
                "realized_pnl": float(pos.realized_pnl),
                "t1_hit": pos.t1_hit,
                "t2_booked": pos.t2_booked,
                "qty": pos.qty,
                "sessions_held": pos.sessions_held,
            }
        )
        await db.commit()
        return 1

    async def _execute_ladder_partial(
        self,
        db: AsyncSession,
        pos: DeliveryPosition,
        *,
        qty: int,
        price: Decimal,
        reason: str,
        user_id: uuid.UUID,
    ) -> bool:
        """Execute a ladder partial (T1/T2) with H-21 CAS + idempotency discipline."""
        is_t1 = reason == "T1_BOOKED"
        claim_col = DeliveryPosition.t1_hit if is_t1 else DeliveryPosition.t2_booked
        async with acquire_position_lock(user_id, pos.id) as acquired:
            if not acquired:
                return False
            cas = await db.execute(
                update(DeliveryPosition)
                .where(
                    DeliveryPosition.id == pos.id,
                    DeliveryPosition.status == "OPEN",
                    claim_col.is_(False),
                )
                .values(**{"t1_hit": True} if is_t1 else {"t2_booked": True})
            )
            if (cast("CursorResult[Any]", cas).rowcount or 0) != 1:
                return True  # already claimed by a concurrent cycle
            await db.commit()
            if is_t1:
                pos.t1_hit = True
            else:
                pos.t2_booked = True
            try:
                exit_id = await self._submit_exit_order(
                    db,
                    pos,
                    qty=qty,
                    price=price,
                    idempotency_key=f"del-sell-{'t1' if is_t1 else 't2'}-{pos.id}",
                )
            except ValidationError:
                # Definite broker rejection: re-arm the rung.
                await db.execute(
                    update(DeliveryPosition)
                    .where(DeliveryPosition.id == pos.id)
                    .values(**{"t1_hit": False} if is_t1 else {"t2_booked": False})
                )
                await db.commit()
                if is_t1:
                    pos.t1_hit = False
                else:
                    pos.t2_booked = False
                raise
            sell_charges = calculate_cnc_charges(qty, float(price), "SELL")["total_charges"]
            pos.total_charges_inr = (pos.total_charges_inr + _dec(sell_charges)).quantize(Decimal("0.01"))
            if pos.mode == "LIVE":
                pos.exit_order_id = exit_id
            else:
                partial_pnl = ((price - pos.avg_price) * Decimal(qty)).quantize(Decimal("0.01"))
                pos.realized_pnl = (pos.realized_pnl + partial_pnl).quantize(Decimal("0.01"))
                pos.qty = pos.qty - qty
            if is_t1 and pos.trailing_sl < pos.avg_price:
                pos.trailing_sl = pos.avg_price
                pos.stop_loss = pos.avg_price
            await self.notifier.emit(
                db,
                user_id=user_id,
                event_type=NotificationType.TARGET_REACHED,
                severity="INFO",
                title=f"Delivery {'T1' if is_t1 else 'T2'} Booked: {pos.symbol}",
                message=(
                    f"{pos.symbol} booked {qty} @ ₹{price} ({reason}). "
                    f"Remaining {pos.qty}; stop ₹{pos.trailing_sl}."
                ),
                dedup_key=f"delivery-{'t1' if is_t1 else 't2'}-{pos.id}",
            )
            await db.commit()
            return True

    async def _execute_ladder_full_exit(
        self,
        db: AsyncSession,
        pos: DeliveryPosition,
        *,
        price: Decimal,
        reason: str,
        user_id: uuid.UUID,
        closed: list[dict[str, Any]],
    ) -> None:
        """Execute a ladder full exit (stop/gap/trail/time/max-hold)."""
        exit_reason = {
            "STOP_LOSS": "STOP_LOSS_TRIGGERED",
            "GAP_STOP": "STOP_LOSS_TRIGGERED",
            "TRAILING_SL": "TRAILING_SL_TRIGGERED",
            "BREAKEVEN_STOP": "TRAILING_SL_TRIGGERED",
            "TIME_STOP": "TIME_STOP",
            "MAX_HOLD": "MAX_HOLD_EXIT",
        }.get(reason, reason)
        async with acquire_position_lock(user_id, pos.id) as acquired:
            if not acquired:
                return
            if pos.mode == "LIVE":
                cas = await db.execute(
                    update(DeliveryPosition)
                    .where(DeliveryPosition.id == pos.id, DeliveryPosition.status == "OPEN")
                    .values(status="EXIT_PENDING", exit_reason=exit_reason)
                )
                if (cast("CursorResult[Any]", cas).rowcount or 0) == 0:
                    return
                exit_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=price)
                pos.exit_order_id = exit_id
                pos.exit_reason = exit_reason
                pos.status = "EXIT_PENDING"
            else:
                exit_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=price)
                sell_charges = calculate_cnc_charges(pos.qty, float(price), "SELL")["total_charges"]
                pos.total_charges_inr = (pos.total_charges_inr + _dec(sell_charges)).quantize(Decimal("0.01"))
                pnl_chunk = ((price - pos.avg_price) * Decimal(pos.qty)).quantize(Decimal("0.01"))
                pos.realized_pnl = (pos.realized_pnl + pnl_chunk).quantize(Decimal("0.01"))
                pos.unrealized_pnl = Decimal("0.00")
                pos.exit_order_id = exit_id
                pos.exit_reason = exit_reason
                pos.status = "CLOSED"
                pos.closed_at = utc_now()
                await self._finalize_closed_position(db, pos)
                closed.append(serialize_position(pos))
            await self.notifier.emit(
                db,
                user_id=user_id,
                event_type=NotificationType.STOP_LOSS_TRIGGERED
                if "STOP" in exit_reason
                else NotificationType.POSITION_EXITED,
                severity="WARNING" if "STOP" in exit_reason else "INFO",
                title=f"Delivery Exit: {pos.symbol}",
                message=f"{pos.symbol} exit @ ₹{price} ({exit_reason}).",
                dedup_key=f"delivery-exit-{pos.id}-{exit_reason}",
            )
            await db.commit()

    async def _finalize_closed_position(self, db: AsyncSession, pos: DeliveryPosition) -> None:
        """Journal finalization: net R multiple + factor-ledger outcomes."""
        r_unit = float(pos.r_unit) if pos.r_unit and pos.r_unit > 0 else max(
            0.05, float(pos.avg_price) - float(pos.initial_stop_loss)
        )
        risk_inr = r_unit * max(1, int(pos.initial_qty))
        net_pnl = float(pos.realized_pnl) - float(pos.total_charges_inr)
        pos.realized_r = _dec(round(net_pnl / risk_inr, 4) if risk_inr > 0 else 0.0, "0.000001")
        if pos.signal_id:
            sig = await db.get(DeliverySignal, pos.signal_id)
            if sig is not None:
                breakdown = sig.factor_breakdown or {}
                for factor in ("technical", "volume_delivery", "sector_regime", "fundamental", "news_sentiment"):
                    raw = breakdown.get(factor)
                    if raw is None:
                        continue
                    score = float(raw)
                    db.add(
                        DeliveryFactorOutcome(
                            user_id=pos.user_id,
                            position_id=pos.id,
                            symbol=pos.symbol,
                            factor_name=factor,
                            factor_score=_dec(score, "0.000001"),
                            bucket=bucket_for_score(score),
                            r_multiple=pos.realized_r,
                            won=bool(pos.realized_r and pos.realized_r > 0),
                            regime_state=sig.regime_state or "",
                            closed_at=pos.closed_at or utc_now(),
                        )
                    )


    async def _submit_exit_order(
        self,
        db: AsyncSession,
        pos: DeliveryPosition,
        *,
        qty: int,
        price: Decimal,
        idempotency_key: str | None = None,
    ) -> str:
        if pos.mode != "LIVE":
            return f"PAPER-SELL-{uuid.uuid4().hex[:8].upper()}"

        # H-21: T1 sells pass a deterministic key so a retry after an
        # uncertain outcome reconciles to the same broker order row.
        idemp_key = idempotency_key or f"del-sell-{pos.id}-{qty}-{uuid.uuid4().hex[:8]}"
        existing = await db.scalar(select(BrokerOrder).where(BrokerOrder.idempotency_key == idemp_key))
        if existing is not None:
            if existing.broker_order_id:
                return existing.broker_order_id
            if existing.status in {"PENDING_SUBMIT", "PENDING_FILL", "UNCERTAIN_RECONCILE"}:
                raise BrokerError(
                    f"CNC exit {idemp_key} already submitted (status {existing.status}); reconcile required"
                )
        order_tag = f"DELX_{pos.id.hex[:6]}_{pos.symbol}"[:20]
        limit_px = ((price * Decimal("0.995") / Decimal("0.05")).quantize(Decimal("1")) * Decimal("0.05")).quantize(
            Decimal("0.01")
        )
        limit_px = max(Decimal("0.05"), limit_px)
        if existing is not None:
            # Definite prior rejection: reuse the deterministic row for the
            # retry instead of violating the idempotency-key uniqueness.
            existing.status = "PENDING_SUBMIT"
            existing.rejection_reason = None
            existing.quantity = qty
            existing.limit_price = limit_px
            existing.order_tag = order_tag
            broker_order = existing
        else:
            broker_order = BrokerOrder(
                user_id=pos.user_id,
                idempotency_key=idemp_key,
                broker_name=getattr(self.broker, "adapter_name", "angel_one"),
                broker_order_id=None,
                order_tag=order_tag,
                order_purpose="EXIT",
                exchange=pos.exchange or "NSE",
                trading_symbol=pos.trading_symbol or f"{pos.symbol}-EQ",
                symbol_token=pos.symbol_token,
                side="SELL",
                order_type="LIMIT",
                product_type="DELIVERY",
                limit_price=limit_px,
                quantity=qty,
                filled_quantity=0,
                average_fill_price=None,
                status="PENDING_SUBMIT",
            )
            db.add(broker_order)
        await db.commit()

        req = BrokerOrderRequest(
            exchange=pos.exchange or "NSE",
            trading_symbol=pos.trading_symbol or f"{pos.symbol}-EQ",
            symbol_token=pos.symbol_token,
            side="SELL",
            order_type="LIMIT",
            product_type="DELIVERY",
            variety="NORMAL",
            duration="DAY",
            quantity=qty,
            price=limit_px,
            trigger_price=Decimal("0.00"),
            order_tag=order_tag,
            idempotency_key=idemp_key,
        )
        try:
            res = await self.broker.place_order(req)
        except (BrokerError, Exception) as exc:
            broker_order.status = "UNCERTAIN_RECONCILE"
            broker_order.rejection_reason = str(exc)
            await db.commit()
            raise BrokerError(f"CNC live exit submission error (reconcile required): {exc}") from exc

        if res.uncertain:
            broker_order.status = "UNCERTAIN_RECONCILE"
            broker_order.broker_order_id = res.broker_order_id
            broker_order.rejection_reason = res.message
            broker_order.raw_response = res.raw_response
            await db.commit()
            raise BrokerError(f"CNC live exit status uncertain: {res.message}")

        if not res.accepted:
            broker_order.status = "REJECTED"
            broker_order.broker_order_id = res.broker_order_id
            broker_order.rejection_reason = res.message
            broker_order.raw_response = res.raw_response
            await db.commit()
            raise ValidationError(f"Broker rejected CNC exit order: {res.message}")

        broker_order.broker_order_id = res.broker_order_id or idemp_key
        broker_order.filled_quantity = 0
        broker_order.average_fill_price = None
        broker_order.status = "PENDING_FILL"
        broker_order.raw_response = res.raw_response
        return broker_order.broker_order_id

    _SETTINGS_KEY = "equity_delivery_settings"

    @staticmethod
    def _normalize_delivery_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
        defaults = {
            "capital_inr": 100_000.0,
            "capital_is_example": True,
            "max_sector_pct": 35.0,
            "max_deployed_pct": 85.0,
            "auto_trade_paper": False,
            "risk_per_trade_pct": 1.0,
            "paper_proof_mode": True,
            "max_positions": 6,
            "heat_cap_pct": 4.0,
            "max_sector_risk_pct": 25.0,
            "cash_reserve_pct": 20.0,
        }
        if not isinstance(raw, dict):
            return defaults
        return {
            "capital_inr": float(raw.get("capital_inr", defaults["capital_inr"])),
            "capital_is_example": bool(raw.get("capital_is_example", False)),
            "max_sector_pct": float(raw.get("max_sector_pct", defaults["max_sector_pct"])),
            "max_deployed_pct": float(raw.get("max_deployed_pct", defaults["max_deployed_pct"])),
            "auto_trade_paper": bool(raw.get("auto_trade_paper", defaults["auto_trade_paper"])),
            "risk_per_trade_pct": float(raw.get("risk_per_trade_pct", defaults["risk_per_trade_pct"])),
            "paper_proof_mode": bool(raw.get("paper_proof_mode", defaults["paper_proof_mode"])),
            "max_positions": int(raw.get("max_positions", defaults["max_positions"])),
            "heat_cap_pct": float(raw.get("heat_cap_pct", defaults["heat_cap_pct"])),
            "max_sector_risk_pct": float(
                raw.get("max_sector_risk_pct", defaults["max_sector_risk_pct"])
            ),
            "cash_reserve_pct": float(raw.get("cash_reserve_pct", defaults["cash_reserve_pct"])),
        }

    @staticmethod
    async def get_delivery_settings(
        user_id: uuid.UUID,
        *,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        cache_key = f"delivery:prefs:{user_id}"
        cached = await shared_cache.get_json(cache_key)
        if isinstance(cached, dict):
            return EquityDeliveryService._normalize_delivery_settings(cached)
        if db is not None:
            row = await db.scalar(
                select(UserSetting).where(
                    UserSetting.user_id == user_id,
                    UserSetting.setting_key == EquityDeliveryService._SETTINGS_KEY,
                )
            )
            if row is not None and isinstance(row.setting_value, dict):
                clean = EquityDeliveryService._normalize_delivery_settings(row.setting_value)
                await shared_cache.set_json(cache_key, clean, ttl_seconds=2_592_000)
                return clean
        return EquityDeliveryService._normalize_delivery_settings(None)

    @staticmethod
    async def update_delivery_settings(
        user_id: uuid.UUID,
        *,
        capital_inr: float,
        max_sector_pct: float,
        max_deployed_pct: float,
        auto_trade_paper: bool,
        risk_per_trade_pct: float = 1.0,
        paper_proof_mode: bool = True,
        max_positions: int = 6,
        heat_cap_pct: float = 4.0,
        max_sector_risk_pct: float = 25.0,
        cash_reserve_pct: float = 20.0,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        clean = {
            "capital_inr": round(max(10_000.0, float(capital_inr)), 2),
            "capital_is_example": False,
            "max_sector_pct": round(max(10.0, min(100.0, float(max_sector_pct))), 1),
            "max_deployed_pct": round(max(20.0, min(100.0, float(max_deployed_pct))), 1),
            "auto_trade_paper": bool(auto_trade_paper),
            "risk_per_trade_pct": round(max(0.1, min(3.0, float(risk_per_trade_pct))), 2),
            "paper_proof_mode": bool(paper_proof_mode),
            "max_positions": int(max(1, min(20, int(max_positions)))),
            "heat_cap_pct": round(max(0.5, min(15.0, float(heat_cap_pct))), 2),
            "max_sector_risk_pct": round(max(5.0, min(60.0, float(max_sector_risk_pct))), 1),
            "cash_reserve_pct": round(max(0.0, min(60.0, float(cash_reserve_pct))), 1),
        }
        if db is not None:
            row = await db.scalar(
                select(UserSetting).where(
                    UserSetting.user_id == user_id,
                    UserSetting.setting_key == EquityDeliveryService._SETTINGS_KEY,
                )
            )
            if row is None:
                db.add(
                    UserSetting(
                        user_id=user_id,
                        setting_key=EquityDeliveryService._SETTINGS_KEY,
                        setting_value=clean,
                    )
                )
            else:
                row.setting_value = clean
            async with acquire_sqlite_write_lock(db):
                await db.commit()
        await shared_cache.set_json(f"delivery:prefs:{user_id}", clean, ttl_seconds=2_592_000)
        return clean

    async def search_instruments(self, db: AsyncSession, *, query: str = "", limit: int = 15) -> list[dict[str, str]]:
        await self.market_svc.ensure_instruments_synced(db)
        q_clean = query.strip().upper()
        stmt = select(Instrument).where(Instrument.is_active.is_(True), Instrument.instrument_type == "EQ")
        if q_clean:
            pattern = f"%{q_clean}%"
            stmt = stmt.where(
                func.upper(Instrument.underlying_name).like(pattern)
                | func.upper(Instrument.trading_symbol).like(pattern)
            )
        rows = (await db.scalars(stmt.order_by(Instrument.underlying_name).limit(limit))).all()
        return [
            {
                "symbol": r.underlying_name.upper(),
                "trading_symbol": r.trading_symbol,
                "exchange": r.exchange,
                "token": r.token,
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Advanced upgrade: factor ledger, portfolio risk, plans, journal
    # ------------------------------------------------------------------

    async def _precision_factor_weights(
        self, db: AsyncSession, user_id: uuid.UUID, horizon: DeliveryHorizon
    ) -> dict[str, float] | None:
        """Precision-weighted ensemble weights from the factor ledger.

        Returns None (base weights) until the ledger has enough evidence.
        """
        from app.equity_delivery.ensemble import HORIZON_WEIGHTS

        rows = (
            await db.scalars(
                select(DeliveryFactorOutcome).where(DeliveryFactorOutcome.user_id == user_id)
            )
        ).all()
        if not rows:
            return None
        outcomes = [
            FactorOutcome(r.factor_name, float(r.factor_score), float(r.r_multiple), bool(r.won))
            for r in rows
        ]
        precisions = compute_factor_precision(outcomes)
        if not any(p.evidence_status == "PROVEN" for p in precisions.values()):
            return None
        return precision_weighted_weights(dict(HORIZON_WEIGHTS[horizon]), precisions)

    async def _open_risk_positions(
        self, db: AsyncSession, *, user_id: uuid.UUID
    ) -> list[OpenRiskPosition]:
        rows = (
            await db.scalars(
                select(DeliveryPosition).where(
                    DeliveryPosition.user_id == user_id,
                    DeliveryPosition.status == "OPEN",
                )
            )
        ).all()
        return [
            OpenRiskPosition(
                symbol=p.symbol,
                sector=p.sector or "General",
                qty=int(p.qty),
                entry_price=float(p.avg_price),
                current_price=float(p.current_price),
                stop_loss=float(p.trailing_sl),
            )
            for p in rows
        ]

    async def _equity_points(
        self, db: AsyncSession, *, user_id: uuid.UUID, capital_inr: float
    ) -> list[float]:
        closed = (
            await db.scalars(
                select(DeliveryPosition)
                .where(
                    DeliveryPosition.user_id == user_id,
                    DeliveryPosition.status == "CLOSED",
                )
                .order_by(DeliveryPosition.closed_at)
            )
        ).all()
        points = [capital_inr]
        running = capital_inr
        for p in closed:
            running += float(p.realized_pnl) - float(p.total_charges_inr)
            points.append(running)
        open_rows = (
            await db.scalars(
                select(DeliveryPosition).where(
                    DeliveryPosition.user_id == user_id,
                    DeliveryPosition.status == "OPEN",
                )
            )
        ).all()
        unrealized = sum(float(p.unrealized_pnl) for p in open_rows)
        points.append(running + unrealized)
        return points

    async def _portfolio_decision(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        prefs: dict[str, Any],
        proposed_sector: str | None = None,
        proposed_risk_inr: float = 0.0,
        proposed_value_inr: float = 0.0,
    ) -> PortfolioRiskDecision:
        capital = float(prefs["capital_inr"])
        return evaluate_portfolio_risk(
            capital_inr=capital,
            open_positions=await self._open_risk_positions(db, user_id=user_id),
            equity_points=await self._equity_points(db, user_id=user_id, capital_inr=capital),
            proposed_sector=proposed_sector,
            proposed_risk_inr=proposed_risk_inr,
            proposed_value_inr=proposed_value_inr,
            heat_cap_pct=float(prefs["heat_cap_pct"]),
            sector_risk_cap_pct=float(prefs["max_sector_risk_pct"]),
            max_positions=int(prefs["max_positions"]),
            cash_reserve_min_pct=float(prefs["cash_reserve_pct"]),
        )

    async def monitor_plans(self, db: AsyncSession, *, user_id: uuid.UUID) -> dict[str, Any]:
        """Evaluate WAITING plans: trigger -> paper entry (proof mode),
        expire after 3 sessions, invalidate on structure break."""
        prefs = await self.get_delivery_settings(user_id, db=db)
        today_ist_dt = utc_now().astimezone(IST).date()
        today_str = today_ist_dt.isoformat()
        stale_triggered = (
            await db.scalars(
                select(DeliveryTradePlan).where(
                    DeliveryTradePlan.user_id == user_id,
                    DeliveryTradePlan.status == PLAN_TRIGGERED,
                    DeliveryTradePlan.actionable.is_(False),
                    DeliveryTradePlan.valid_until.is_not(None),
                    DeliveryTradePlan.valid_until < today_ist_dt,
                )
            )
        ).all()
        expired_stale = 0
        for st_plan in stale_triggered:
            st_plan.status = PLAN_EXPIRED
            st_plan.status_reason = "Expired past valid-until date (non-actionable)"
            expired_stale += 1
        if expired_stale:
            async with acquire_sqlite_write_lock(db):
                await db.commit()

        plans = (
            await db.scalars(
                select(DeliveryTradePlan).where(
                    DeliveryTradePlan.user_id == user_id,
                    DeliveryTradePlan.status == PLAN_WAITING,
                )
            )
        ).all()
        if not plans:
            return {"checked": 0, "triggered": 0, "entered": 0, "expired": expired_stale, "invalidated": 0}
        profile = await get_or_create_risk_profile(db, user_id)
        quotes = await self._resolve_live_quotes_for_symbols(db, [p.symbol for p in plans])
        counts = {"checked": len(plans), "triggered": 0, "entered": 0, "expired": expired_stale, "invalidated": 0}
        for plan in plans:
            entered_this_plan = False
            q = quotes.get(plan.symbol.upper())
            if q is None or q.ltp <= Decimal("0"):
                continue
            if plan.last_session_date != today_str:
                plan.sessions_waiting = int(plan.sessions_waiting or 0) + 1
                plan.last_session_date = today_str
            bar_high = float(q.high_price) if q.high_price else float(q.ltp)
            bar_low = float(q.low_price) if q.low_price else float(q.ltp)
            new_status, reason = evaluate_plan_trigger(
                status=plan.status,
                sessions_waiting=int(plan.sessions_waiting or 0),
                trigger_price=float(plan.trigger_price),
                no_chase_price=float(plan.no_chase_price),
                stop_loss=float(plan.stop_loss),
                bar_high=bar_high,
                bar_low=bar_low,
                bar_close=float(q.ltp),
            )
            if new_status == PLAN_TRIGGERED:
                counts["triggered"] += 1
                entered = False
                if plan.actionable and (prefs.get("paper_proof_mode") or prefs.get("auto_trade_paper")):
                    if profile.kill_switch_active:
                        plan.status_reason = "Trigger fired but kill switch is active"
                    else:
                        entered = await self._enter_paper_from_plan(
                            db, plan, fill_price=q.ltp, prefs=prefs
                        )
                if entered:
                    entered_this_plan = True
                    counts["entered"] += 1
                else:
                    plan.status = PLAN_TRIGGERED
                    plan.status_reason = reason or "Trigger fired"
                    await self.notifier.emit(
                        db,
                        user_id=user_id,
                        event_type=NotificationType.NEW_OPPORTUNITY,
                        severity="INFO",
                        title=f"Delivery Plan Triggered: {plan.symbol}",
                        message=(
                            f"{plan.symbol} trigger ₹{plan.trigger_price} fired @ ₹{q.ltp}. "
                            f"Stop ₹{plan.stop_loss} · T1 ₹{plan.target_1} / T2 ₹{plan.target_2}."
                        ),
                        dedup_key=f"delivery-plan-trigger-{plan.id}",
                    )
            elif new_status == PLAN_EXPIRED:
                plan.status = PLAN_EXPIRED
                plan.status_reason = reason
                counts["expired"] += 1
            elif new_status == PLAN_INVALIDATED:
                plan.status = PLAN_INVALIDATED
                plan.status_reason = reason
                counts["invalidated"] += 1
            if not entered_this_plan:
                async with acquire_sqlite_write_lock(db):
                    await db.commit()
        return counts

    async def _enter_paper_from_plan(
        self,
        db: AsyncSession,
        plan: DeliveryTradePlan,
        *,
        fill_price: Decimal,
        prefs: dict[str, Any],
    ) -> bool:
        """Create a PAPER position from a triggered actionable plan."""
        if plan.signal_id is None or plan.user_id is None:
            return False
        sig = await db.get(DeliverySignal, plan.signal_id)
        if sig is None or sig.status != "PENDING":
            return False
        decision = await self._portfolio_decision(
            db,
            user_id=plan.user_id,
            prefs=prefs,
            proposed_sector=plan.sector,
            proposed_risk_inr=float(plan.risk_inr),
            proposed_value_inr=float(fill_price) * int(plan.suggested_qty),
        )
        if not decision.allowed or int(plan.suggested_qty) < 1:
            plan.status_reason = "Trigger fired but portfolio gate blocked paper entry: " + "; ".join(
                decision.reasons
            )
            return False
        qty = int(plan.suggested_qty)
        pos = DeliveryPosition(
            user_id=plan.user_id,
            signal_id=sig.id,
            symbol=plan.symbol,
            trading_symbol=sig.trading_symbol or f"{plan.symbol}-EQ",
            exchange=sig.exchange or "NSE",
            symbol_token=sig.symbol_token,
            sector=plan.sector,
            horizon=plan.horizon,
            mode="PAPER",
            product_type="DELIVERY",
            initial_qty=qty,
            qty=qty,
            avg_price=fill_price,
            current_price=fill_price,
            highest_price=fill_price,
            atr_14=plan.atr_14,
            initial_stop_loss=plan.stop_loss,
            stop_loss=plan.stop_loss,
            trailing_sl=plan.stop_loss,
            target_1=plan.target_1,
            target_2=plan.target_2,
            t1_hit=False,
            unrealized_pnl=Decimal("0.00"),
            realized_pnl=Decimal("0.00"),
            broker_order_id=f"PAPER-CNC-{uuid.uuid4().hex[:8].upper()}",
            status="OPEN",
            plan_id=plan.id,
            setup_type=plan.setup_type,
            r_unit=(fill_price - plan.stop_loss) if fill_price > plan.stop_loss else plan.r_unit,
            plan_entry_price=plan.trigger_price,
            total_charges_inr=_dec(calculate_cnc_charges(qty, float(fill_price), "BUY")["total_charges"]),
        )
        sig.status = "APPROVED"
        plan.status = PLAN_ENTERED
        plan.status_reason = "Paper entry on trigger (proof mode)"
        db.add(pos)
        await db.flush()
        plan.position_id = pos.id
        await self.notifier.emit(
            db,
            user_id=plan.user_id,
            event_type=NotificationType.ORDER_ACCEPTED,
            severity="INFO",
            title=f"Delivery Paper Entry: {plan.symbol}",
            message=(
                f"PAPER BUY {qty} {plan.symbol} @ ₹{fill_price} · SL ₹{plan.stop_loss} · "
                f"T1 ₹{plan.target_1} / T2 ₹{plan.target_2} (plan trigger)"
            ),
            dedup_key=f"delivery-plan-entry-{plan.id}",
        )
        async with acquire_sqlite_write_lock(db):
            await db.commit()
        return True

    async def list_plans(
        self, db: AsyncSession, *, user_id: uuid.UUID, status: str | None = None
    ) -> list[dict[str, Any]]:
        stmt = select(DeliveryTradePlan).where(DeliveryTradePlan.user_id == user_id)
        norm = (status or "ALL").strip().upper()
        if norm != "ALL":
            stmt = stmt.where(DeliveryTradePlan.status == norm)
        stmt = stmt.order_by(desc(DeliveryTradePlan.created_at)).limit(100)
        rows = (await db.scalars(stmt)).all()
        quotes = await self._resolve_live_quotes_for_symbols(
            db, [r.symbol for r in rows if r.status in {PLAN_WAITING, PLAN_TRIGGERED}]
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            q = quotes.get(r.symbol.upper())
            out.append(serialize_plan(r, live_ltp=float(q.ltp) if q and q.ltp > 0 else None))
        return out

    async def get_portfolio_risk(self, db: AsyncSession, *, user_id: uuid.UUID) -> dict[str, Any]:
        prefs = await self.get_delivery_settings(user_id, db=db)
        decision = await self._portfolio_decision(db, user_id=user_id, prefs=prefs)
        regime_payload: dict[str, Any] = {"state": "UNAVAILABLE", "size_multiplier": 0.5, "reasons": []}
        with contextlib.suppress(Exception):
            _, nifty_bars = await self.market_svc.get_candles(db, "NIFTY", timeframe="1D", limit=260)
            regime_payload = compute_regime(
                [float(b.close_price) for b in nifty_bars]
            ).to_dict()
        payload = decision.to_dict()
        payload.update(
            {
                "capital_inr": float(prefs["capital_inr"]),
                "capital_is_example": bool(prefs["capital_is_example"]),
                "cash_reserve_min_pct": float(prefs["cash_reserve_pct"]),
                "regime": regime_payload,
            }
        )
        return payload

    async def _journal_trades(self, db: AsyncSession, *, user_id: uuid.UUID) -> list[JournalTrade]:
        rows = (
            await db.scalars(
                select(DeliveryPosition)
                .where(
                    DeliveryPosition.user_id == user_id,
                    DeliveryPosition.mode == "PAPER",
                    DeliveryPosition.status == "CLOSED",
                )
                .order_by(DeliveryPosition.closed_at)
            )
        ).all()
        trades: list[JournalTrade] = []
        for p in rows:
            trades.append(
                JournalTrade(
                    symbol=p.symbol,
                    entry_date=p.created_at.date() if p.created_at else utc_now().date(),
                    exit_date=p.closed_at.date() if p.closed_at else None,
                    r_multiple=float(p.realized_r) if p.realized_r is not None else None,
                    pnl_inr=float(p.realized_pnl) - float(p.total_charges_inr),
                    setup_type=p.setup_type or "LEGACY",
                )
            )
        return trades

    async def get_journal(self, db: AsyncSession, *, user_id: uuid.UUID) -> dict[str, Any]:
        rows = (
            await db.scalars(
                select(DeliveryPosition)
                .where(
                    DeliveryPosition.user_id == user_id,
                    DeliveryPosition.mode == "PAPER",
                    DeliveryPosition.status == "CLOSED",
                )
                .order_by(desc(DeliveryPosition.closed_at))
                .limit(200)
            )
        ).all()
        trades_out: list[dict[str, Any]] = []
        for p in rows:
            entry = float(p.avg_price)
            exit_px = float(p.current_price)
            slippage = None
            if p.plan_entry_price and float(p.plan_entry_price) > 0:
                slippage = round(
                    ((entry - float(p.plan_entry_price)) / float(p.plan_entry_price)) * 100.0, 3
                )
            trades_out.append(
                {
                    "id": str(p.id),
                    "symbol": p.symbol,
                    "sector": p.sector,
                    "entry_date": p.created_at.date().isoformat() if p.created_at else None,
                    "exit_date": p.closed_at.date().isoformat() if p.closed_at else None,
                    "entry_price": entry,
                    "exit_price": exit_px,
                    "qty": int(p.initial_qty),
                    "r_multiple": float(p.realized_r) if p.realized_r is not None else None,
                    "return_pct": round(((exit_px - entry) / entry) * 100.0, 2) if entry > 0 else None,
                    "pnl_inr": round(float(p.realized_pnl) - float(p.total_charges_inr), 2),
                    "mae_pct": float(p.mae_pct),
                    "mfe_pct": float(p.mfe_pct),
                    "hold_sessions": int(p.sessions_held or 0),
                    "exit_reason": p.exit_reason,
                    "setup_type": p.setup_type or "LEGACY",
                    "plan_vs_actual_slippage_pct": slippage,
                }
            )
        return {
            "trades": trades_out,
            "summary": journal_summary(await self._journal_trades(db, user_id=user_id)),
        }

    async def get_paper_proof(self, db: AsyncSession, *, user_id: uuid.UUID) -> dict[str, Any]:
        prefs = await self.get_delivery_settings(user_id, db=db)
        proof = evaluate_paper_proof(
            await self._journal_trades(db, user_id=user_id),
            capital_inr=float(prefs["capital_inr"]),
        )
        settings = get_settings()
        lock_reasons: list[str] = []
        if not proof["all_met"]:
            lock_reasons.append("Paper-proof criteria not yet met")
        if not settings.equity_delivery_live_enabled:
            lock_reasons.append("EQUITY_DELIVERY_LIVE_ENABLED is off")
        if settings.trading_mode != TradingMode.LIVE_APPROVAL_REQUIRED:
            lock_reasons.append("Trading mode is not LIVE_APPROVAL_REQUIRED")
        if not settings.live_execution_enabled:
            lock_reasons.append("Live execution is disabled in Settings")
        proof["live_locked"] = bool(lock_reasons)
        proof["live_lock_reasons"] = lock_reasons
        return proof

    async def run_walkforward_backtest(
        self,
        db: AsyncSession,
        *,
        symbols: list[str] | None = None,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        lookback_days: int = 365,
        capital_inr: float = 100_000.0,
    ) -> dict[str, Any]:
        await self.market_svc.ensure_instruments_synced(db)
        pool = get_delivery_universe(
            custom_watchlist=symbols or None,
            breakout_radar=(horizon == DeliveryHorizon.BREAKOUT_RADAR),
        )
        if symbols:
            wanted = {s.strip().upper().removesuffix("-EQ") for s in symbols}
            pool = [c for c in pool if c.symbol in wanted][:20]
        else:
            pool = pool[:20]
        candles_by_symbol: dict[str, list] = {}
        for cand in pool:
            with contextlib.suppress(Exception):
                _, candles = await self.market_svc.get_candles(
                    db, cand.symbol, timeframe="1D", limit=max(300, lookback_days + 160)
                )
                if candles:
                    candles_by_symbol[cand.symbol] = candles
        _, nifty_candles = await self.market_svc.get_candles(
            db, "NIFTY", timeframe="1D", limit=max(300, lookback_days + 160)
        )
        sector_candles: dict[str, list] = {}
        for sector_index in sorted({c.sector_index for c in pool}):
            if sector_index in {"NIFTY", ""}:
                continue
            with contextlib.suppress(Exception):
                _, sec = await self.market_svc.get_candles(
                    db, sector_index, timeframe="1D", limit=max(300, lookback_days + 160)
                )
                if sec:
                    sector_candles[sector_index] = sec
        bt = WalkForwardDeliveryBacktester()
        return bt.run(
            candidates=[c for c in pool if c.symbol in candles_by_symbol],
            candles_by_symbol=candles_by_symbol,
            nifty_candles=nifty_candles,
            sector_candles=sector_candles,
            horizon=horizon,
            capital_inr=capital_inr,
        )

    async def get_universe_board(self, db: AsyncSession, *, user_id: uuid.UUID) -> dict[str, Any]:
        """Latest scan's universe verdicts (from persisted signals/plans)."""
        signals = (
            await db.scalars(
                select(DeliverySignal)
                .where(DeliverySignal.user_id == user_id)
                .order_by(desc(DeliverySignal.created_at))
                .limit(100)
            )
        ).all()
        tiers = {"CORE": 0, "MOMENTUM": 0, "WATCH_ONLY": 0}
        candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        for sig in signals:
            if sig.symbol in seen:
                continue
            seen.add(sig.symbol)
            tier = sig.universe_tier or "WATCH_ONLY"
            if tier in tiers:
                tiers[tier] += 1
            candidates.append(
                {
                    "symbol": sig.symbol,
                    "sector": sig.sector,
                    "tier": tier,
                    "median_turnover_cr": None,
                    "delivery_volume_ok": None,
                    "surveillance": None,
                    "veto_reasons": sig.veto_reasons or [],
                }
            )
        return {
            "tiers": tiers,
            "surveillance_source_status": "SEE_SCAN",
            "candidates": candidates,
        }

    async def add_on_position(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        position_id: uuid.UUID,
        add_qty: int,
    ) -> dict[str, Any]:
        """Pyramid add-on: only on >= +1R progress with a raised stop."""
        pos = await db.scalar(
            select(DeliveryPosition).where(
                DeliveryPosition.id == position_id,
                DeliveryPosition.user_id == user_id,
            )
        )
        if pos is None:
            raise NotFoundError("DeliveryPosition", str(position_id))
        if pos.status != "OPEN":
            raise ConflictError("Cannot add to a closed Delivery position")
        if pos.mode != "PAPER":
            raise AuthorizationError("Pyramid add-ons are paper-only until live proof completes")
        quote = await self.broker.get_quote(
            pos.exchange, pos.symbol_token, pos.trading_symbol or f"{pos.symbol}-EQ"
        )
        if quote.ltp <= Decimal("0"):
            raise SafetyViolationError("No fresh quote for add-on pricing")
        r_unit = float(pos.r_unit) if pos.r_unit and pos.r_unit > 0 else max(
            0.05, float(pos.avg_price) - float(pos.initial_stop_loss)
        )
        ladder = LadderState(
            entry_price=float(pos.avg_price),
            initial_stop=round(float(pos.avg_price) - r_unit, 2),
            qty_initial=int(pos.initial_qty),
            atr=float(pos.atr_14),
            stop=float(pos.trailing_sl),
            qty_open=int(pos.qty),
            t1_booked=bool(pos.t1_hit),
            t2_booked=bool(pos.t2_booked),
        )
        ok, reasons = validate_add_on(ladder, add_price=float(quote.ltp), add_qty=int(add_qty))
        if not ok:
            raise SafetyViolationError(
                "Pyramid add-on rejected: " + "; ".join(reasons),
                code="PYRAMID_REJECTED",
                details={"reasons": reasons},
            )
        prefs = await self.get_delivery_settings(user_id, db=db)
        decision = await self._portfolio_decision(
            db,
            user_id=user_id,
            prefs=prefs,
            proposed_sector=pos.sector,
            proposed_risk_inr=float(quote.ltp - pos.trailing_sl) * int(add_qty)
            if quote.ltp > pos.trailing_sl
            else 0.0,
            proposed_value_inr=float(quote.ltp) * int(add_qty),
        )
        if not decision.allowed:
            raise ValidationError("Portfolio risk gate blocked add-on: " + "; ".join(decision.reasons))
        add_pos = DeliveryPosition(
            user_id=user_id,
            signal_id=pos.signal_id,
            symbol=pos.symbol,
            trading_symbol=pos.trading_symbol,
            exchange=pos.exchange,
            symbol_token=pos.symbol_token,
            sector=pos.sector,
            horizon=pos.horizon,
            mode="PAPER",
            product_type="DELIVERY",
            initial_qty=int(add_qty),
            qty=int(add_qty),
            avg_price=quote.ltp,
            current_price=quote.ltp,
            highest_price=quote.ltp,
            atr_14=pos.atr_14,
            initial_stop_loss=pos.trailing_sl,
            stop_loss=pos.trailing_sl,
            trailing_sl=pos.trailing_sl,
            target_1=pos.target_1,
            target_2=pos.target_2,
            t1_hit=False,
            unrealized_pnl=Decimal("0.00"),
            realized_pnl=Decimal("0.00"),
            broker_order_id=f"PAPER-CNC-{uuid.uuid4().hex[:8].upper()}",
            status="OPEN",
            plan_id=pos.plan_id,
            setup_type=pos.setup_type,
            r_unit=(quote.ltp - pos.trailing_sl) if quote.ltp > pos.trailing_sl else Decimal("0.00"),
            plan_entry_price=pos.plan_entry_price,
            add_on_of_id=pos.id,
            total_charges_inr=_dec(
                calculate_cnc_charges(int(add_qty), float(quote.ltp), "BUY")["total_charges"]
            ),
        )
        db.add(add_pos)
        await db.commit()
        await db.refresh(add_pos)
        return serialize_position(add_pos)

    async def run_backtest(
        self,
        db: AsyncSession,
        *,
        symbol: str,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        lookback_days: int = 90,
        capital_inr: float = 500_000.0,
    ) -> dict[str, Any]:
        clean_sym = symbol.strip().upper().removesuffix("-EQ")
        await self.market_svc.ensure_instruments_synced(db)
        pool = get_delivery_universe(custom_watchlist=[clean_sym], breakout_radar=True)
        cand = next(
            (c for c in pool if c.symbol == clean_sym),
            EquityCandidate(symbol=clean_sym, sector="Watchlist", min_avg_turnover_cr=5.0),
        )
        _, candles = await self.market_svc.get_candles(
            db, clean_sym, timeframe="1D", limit=max(140, lookback_days + 50)
        )
        bt = DeliveryBacktester(risk_manager=DeliveryRiskManager(total_delivery_capital=capital_inr))
        return bt.run(candidate=cand, candles=candles, horizon=horizon, lookback_days=lookback_days)

    async def get_analytics(self, db: AsyncSession, *, user_id: uuid.UUID) -> dict[str, Any]:
        prefs = await self.get_delivery_settings(user_id, db=db)
        positions = (
            await db.scalars(
                select(DeliveryPosition).where(DeliveryPosition.user_id == user_id)
            )
        ).all()
        open_pos = [p for p in positions if p.status == "OPEN"]
        closed_pos = [p for p in positions if p.status == "CLOSED"]
        wins = [p for p in closed_pos if p.realized_pnl > Decimal("0")]
        gross_win = sum(float(p.realized_pnl) for p in wins)
        gross_loss = abs(sum(float(p.realized_pnl) for p in closed_pos if p.realized_pnl < Decimal("0")))
        profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else round(max(1.0, gross_win), 2)

        cap = max(10_000.0, float(prefs["capital_inr"]))
        deployed = sum(float(p.avg_price) * p.qty for p in open_pos)
        sector_totals: dict[str, float] = {}
        for p in open_pos:
            sec = p.sector or "General"
            sector_totals[sec] = sector_totals.get(sec, 0.0) + (float(p.avg_price) * p.qty)

        sector_exposure = [
            {
                "sector": sec,
                "allocated_inr": round(val, 2),
                "pct_of_capital": round((val / cap) * 100.0, 1),
            }
            for sec, val in sorted(sector_totals.items(), key=lambda kv: kv[1], reverse=True)
        ]
        regime = await shared_cache.get_json("delivery:regime_ctx") or {
            "nifty_regime": "NEUTRAL",
            "fii_bias": "NEUTRAL",
            "event_risk_active": False,
            "nse_bhav_symbols": 0,
            "avg_delivery_pct": None,
        }
        return {
            "closed_trades": len(closed_pos),
            "open_trades": len(open_pos),
            "win_rate_pct": round((len(wins) / len(closed_pos)) * 100.0, 1) if closed_pos else 0.0,
            "profit_factor": profit_factor if closed_pos else 0.0,
            "total_realized_pnl": round(sum(float(p.realized_pnl) for p in positions), 2),
            "deployed_inr": round(deployed, 2),
            "deployed_pct": round((deployed / cap) * 100.0, 1),
            "sector_exposure": sector_exposure,
            "regime": regime,
        }

    async def update_position_risk(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        position_id: uuid.UUID,
        stop_loss: float,
        target_1: float,
        target_2: float,
    ) -> dict[str, Any]:
        pos = await db.scalar(
            select(DeliveryPosition).where(DeliveryPosition.id == position_id, DeliveryPosition.user_id == user_id)
        )
        if pos is None:
            raise NotFoundError("DeliveryPosition", str(position_id))
        if pos.status != "OPEN":
            raise ConflictError("Cannot update risk on a closed Delivery position")
        if stop_loss <= 0 or target_1 <= stop_loss or target_2 < target_1:
            raise ValidationError("Must satisfy 0 < Stop-Loss < Target 1 <= Target 2")

        pos.stop_loss = _dec(stop_loss)
        pos.trailing_sl = _dec(stop_loss)
        pos.target_1 = _dec(target_1)
        pos.target_2 = _dec(target_2)
        await record_audit_log(
            db,
            actor_user_id=user_id,
            action="EQUITY_DELIVERY_RISK_UPDATED",
            resource_type="DeliveryPosition",
            resource_id=str(pos.id),
            details={"stop_loss": stop_loss, "target_1": target_1, "target_2": target_2},
        )
        await db.commit()
        await db.refresh(pos)
        return serialize_position(pos)

    async def recheck_position_with_agents(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        position_id: uuid.UUID,
        use_nim_ai: bool = True,
    ) -> dict[str, Any]:
        pos = await db.scalar(
            select(DeliveryPosition).where(DeliveryPosition.id == position_id, DeliveryPosition.user_id == user_id)
        )
        if pos is None:
            raise NotFoundError("DeliveryPosition", str(position_id))
        if pos.status != "OPEN":
            raise ConflictError("Delivery position is already closed")

        horizon = DeliveryHorizon(pos.horizon)
        scanner = EquityDeliveryScanner(risk_manager=DeliveryRiskManager())
        clean_sym = pos.symbol.strip().upper().removesuffix("-EQ")
        await self.market_svc.ensure_instruments_synced(db)
        pool = get_delivery_universe(custom_watchlist=[clean_sym], breakout_radar=True)
        cand = next(
            (c for c in pool if c.symbol == clean_sym),
            EquityCandidate(symbol=clean_sym, sector=pos.sector or "General", min_avg_turnover_cr=5.0),
        )
        (_, candles), delivery_map = await asyncio.gather(
            self.market_svc.get_candles(db, clean_sym, timeframe="1D", limit=220),
            scanner.delivery_fetcher.get_delivery_map(),
        )
        cached_regime = await shared_cache.get_json("delivery:regime_ctx") or {}
        nifty_regime_label = str(cached_regime.get("nifty_regime") or "NEUTRAL")
        fii_bias = str(cached_regime.get("fii_bias") or "NEUTRAL")
        event_risk_active = bool(cached_regime.get("event_risk_active", False))
        nifty_regime_score = 60.0
        nifty_ret_20d = 0.0
        try:
            _, nifty_bars = await self.market_svc.get_candles(db, "NIFTY", timeframe="1D", limit=90)
            if len(nifty_bars) >= 20:
                nifty_ind = calculate_indicators(nifty_bars, timeframe="1D")
                nifty_reg = classify_market_regime(nifty_ind)
                nifty_regime_label = nifty_reg.regime
                nifty_regime_score = (
                    78.0 if nifty_reg.bias == "BULLISH" else (38.0 if nifty_reg.bias == "BEARISH" else 58.0)
                )
                c0 = float(nifty_bars[-20].close_price)
                c1 = float(nifty_bars[-1].close_price)
                if c0 > 0:
                    nifty_ret_20d = (c1 - c0) / c0
        except Exception:
            pass

        inputs, price, atr14, _ = scanner._compute_candidate_inputs(
            cand,
            candles,
            horizon=horizon,
            is_live_broker=False,
            nifty_regime_label=nifty_regime_label,
            nifty_regime_score=nifty_regime_score,
            nifty_ret_20d=nifty_ret_20d,
            fii_bias=fii_bias,
            event_risk_active=event_risk_active,
            delivery_info=delivery_map.get(cand.symbol),
        )
        assert inputs is not None
        sb = await scanner.sentiment_collector.collect(
            cand.symbol,
            force_refresh=True,
            delivery_accumulation_score=inputs.volume_delivery_score,
        )
        blended = scanner._blend_sentiment_inputs(inputs, sb)
        sig = scanner.ensemble.score_candidate(symbol=cand.symbol, sector=cand.sector, horizon=horizon, inputs=blended)
        plan = scanner.risk_manager.build_risk_plan(
            entry_price=price,
            atr14=atr14,
            horizon=horizon,
            nifty_regime_label=nifty_regime_label,
        )
        hold_days = max(0, (utc_now() - to_utc(pos.created_at)).days) if pos.created_at else 0
        return await scanner.orchestrator.evaluate_holding_recheck(
            db,
            candidate=cand,
            score=sig,
            inputs=blended,
            risk_plan=plan,
            horizon=horizon,
            nifty_regime=nifty_regime_label,
            fii_bias=fii_bias,
            event_risk_active=event_risk_active,
            sentiment_bundle=sb,
            avg_price=float(pos.avg_price),
            current_price=float(price),
            trailing_sl=float(pos.trailing_sl),
            target_1=float(pos.target_1),
            t1_hit=bool(pos.t1_hit),
            hold_days=hold_days,
            use_nim_ai=use_nim_ai,
        )
