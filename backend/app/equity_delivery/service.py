"""Service layer for AI Equity Delivery (CNC): DB persistence, Risk checks, Live/Paper Execution & Trailing Monitor."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, func, select, update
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
from app.core.locks import acquire_position_lock
from app.core.logging import get_logger
from app.core.market_session import get_nse_market_status
from app.core.time_utils import IST, to_ist, to_utc, utc_now
from app.equity_delivery.backtester import DeliveryBacktester
from app.equity_delivery.ensemble import DeliveryHorizon
from app.equity_delivery.risk_manager import (
    DeliveryRiskManager,
    calculate_cnc_charges,
    check_sector_exposure,
)
from app.equity_delivery.scanner import EquityDeliveryScanner
from app.equity_delivery.universe import EquityCandidate, get_delivery_universe
from app.indicators.engine import calculate_indicators
from app.intel.service import is_event_risk_active
from app.market_data.ingestion.service import MarketDataService
from app.market_data.quality.scoring import compute_symbol_data_quality
from app.models.equity_delivery import DeliveryPosition, DeliverySignal
from app.models.market import Instrument
from app.models.trading import BrokerOrder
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
                risk_mgr = DeliveryRiskManager(total_delivery_capital=capital_inr)
                scanner = EquityDeliveryScanner(risk_manager=risk_mgr)

                results = await scanner.scan_live(
                    db,
                    self.broker,
                    horizon=horizon,
                    custom_watchlist=custom_watchlist,
                    sector_filter=sector_filter,
                    min_score=min_score,
                    limit=limit,
                    use_nim_ai=use_nim_ai,
                )

                # Expire older PENDING signals for this user & horizon so the queue stays fresh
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

                created_rows: list[DeliverySignal] = []
                for res in results:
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
                    created_rows.append(row)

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

                # Optional strictly PAPER-only Auto-Pilot for high-agreement STRONG_BUY setups
                prefs = await self.get_delivery_settings(user_id)
                if prefs.get("auto_trade_paper"):
                    auto_count = 0
                    for row in created_rows:
                        if auto_count >= 2:
                            break
                        thesis = row.ai_thesis or {}
                        social_m = thesis.get("social_metrics") or {}
                        verdict = str(thesis.get("ai_verdict") or "").upper()
                        agreement = float(thesis.get("agreement_pct") or 0.0)
                        if (
                            verdict == "STRONG_BUY"
                            and agreement >= 80.0
                            and not social_m.get("hard_negative_catalyst")
                            and not social_m.get("pump_trap_risk")
                        ):
                            with contextlib.suppress(AuthorizationError, ValidationError, ConflictError):
                                await self.approve_signal(
                                    db,
                                    user_id=user_id,
                                    signal_id=row.id,
                                    mode="PAPER",
                                    bypass_sector_cap=False,
                                )
                                await db.refresh(row)
                                auto_count += 1

                return [serialize_signal(r) for r in created_rows]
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
                    select(Instrument).where(
                        Instrument.is_active.is_(True),
                        Instrument.instrument_type == "EQ",
                        (
                            func.upper(Instrument.underlying_name).in_(clean)
                            | func.upper(Instrument.trading_symbol).in_(t_syms)
                        ),
                    )
                )
            ).all()
        )
        if not insts:
            return {}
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

        prefs = await self.get_delivery_settings(user_id)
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
            if (cas.rowcount or 0) == 0:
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
                initial_stop_loss=sig.stop_loss,
                stop_loss=sig.stop_loss,
                trailing_sl=sig.stop_loss,
                target_1=sig.target_1,
                target_2=sig.target_2,
                t1_hit=False,
                unrealized_pnl=Decimal("0.00"),
                realized_pnl=Decimal("0.00"),
                broker_order_id=idemp_key,
                status="PENDING_FILL",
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
                initial_stop_loss=sig.stop_loss,
                stop_loss=sig.stop_loss,
                trailing_sl=sig.stop_loss,
                target_1=sig.target_1,
                target_2=sig.target_2,
                t1_hit=False,
                unrealized_pnl=Decimal("0.00"),
                realized_pnl=Decimal("0.00"),
                broker_order_id=broker_order_id,
                status="OPEN",
            )
            db.add(pos)
            await db.flush()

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
                if (cas.rowcount or 0) == 0:
                    raise ConflictError("Delivery position already closed or exit pending")
                exit_order_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=exit_price)
                pos.exit_order_id = exit_order_id
                pos.exit_reason = reason
                pos.status = "EXIT_PENDING"
            else:
                exit_order_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=exit_price)
                pnl_chunk = ((exit_price - pos.avg_price) * Decimal(pos.qty)).quantize(Decimal("0.01"))
                pos.current_price = exit_price
                pos.realized_pnl = (pos.realized_pnl + pnl_chunk).quantize(Decimal("0.01"))
                pos.unrealized_pnl = Decimal("0.00")
                pos.exit_order_id = exit_order_id
                pos.exit_reason = reason
                pos.status = "CLOSED"
                pos.closed_at = utc_now()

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
            return {"checked": 0, "updated": 0, "closed": [], "mtm_updates": []}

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
        return {"checked": len(positions), "updated": updated, "closed": closed, "mtm_updates": mtm_updates}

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

        # 1. Check stop-loss / trailing SL breach
        if ltp <= pos.trailing_sl:
            reason = "TRAILING_SL_TRIGGERED" if pos.trailing_sl > pos.initial_stop_loss else "STOP_LOSS_TRIGGERED"
            async with acquire_position_lock(user_id, pos.id) as acquired:
                if not acquired:
                    return 0
                if pos.mode == "LIVE":
                    cas = await db.execute(
                        update(DeliveryPosition)
                        .where(DeliveryPosition.id == pos.id, DeliveryPosition.status == "OPEN")
                        .values(status="EXIT_PENDING", exit_reason=reason)
                    )
                    if (cas.rowcount or 0) == 0:
                        return 0
                    exit_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=ltp)
                    pos.exit_order_id = exit_id
                    pos.exit_reason = reason
                    pos.status = "EXIT_PENDING"
                else:
                    exit_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=ltp)
                    pnl_chunk = ((ltp - pos.avg_price) * Decimal(pos.qty)).quantize(Decimal("0.01"))
                    pos.realized_pnl = (pos.realized_pnl + pnl_chunk).quantize(Decimal("0.01"))
                    pos.unrealized_pnl = Decimal("0.00")
                    pos.exit_order_id = exit_id
                    pos.exit_reason = reason
                    pos.status = "CLOSED"
                    pos.closed_at = utc_now()
                    closed.append(serialize_position(pos))
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.STOP_LOSS_TRIGGERED,
                    severity="WARNING",
                    title=f"Delivery SL Hit: {pos.symbol}",
                    message=f"{pos.symbol} exit submitted @ ₹{ltp} ({reason}).",
                    dedup_key=f"delivery-sl-{pos.id}",
                )
            await db.commit()
            return 1

        # 2. Check Target 2 full profit exit
        if ltp >= pos.target_2:
            async with acquire_position_lock(user_id, pos.id) as acquired:
                if not acquired:
                    return 0
                if pos.mode == "LIVE":
                    cas = await db.execute(
                        update(DeliveryPosition)
                        .where(DeliveryPosition.id == pos.id, DeliveryPosition.status == "OPEN")
                        .values(status="EXIT_PENDING", exit_reason="TARGET_2_REACHED")
                    )
                    if (cas.rowcount or 0) == 0:
                        return 0
                    exit_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=ltp)
                    pos.exit_order_id = exit_id
                    pos.exit_reason = "TARGET_2_REACHED"
                    pos.status = "EXIT_PENDING"
                else:
                    exit_id = await self._submit_exit_order(db, pos, qty=pos.qty, price=ltp)
                    pnl_chunk = ((ltp - pos.avg_price) * Decimal(pos.qty)).quantize(Decimal("0.01"))
                    pos.realized_pnl = (pos.realized_pnl + pnl_chunk).quantize(Decimal("0.01"))
                    pos.unrealized_pnl = Decimal("0.00")
                    pos.exit_order_id = exit_id
                    pos.exit_reason = "TARGET_2_REACHED"
                    pos.status = "CLOSED"
                    pos.closed_at = utc_now()
                    closed.append(serialize_position(pos))
                await self.notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.TARGET_REACHED,
                    severity="INFO",
                    title=f"Delivery Target 2 Hit: {pos.symbol}",
                    message=f"{pos.symbol} target 2 exit submitted @ ₹{ltp}.",
                    dedup_key=f"delivery-t2-{pos.id}",
                )
            await db.commit()
            return 1

        # 3. Check Target 1 staged 50% booking + breakeven SL lock.
        # H-21: position lock + CAS claim on t1_hit committed BEFORE the
        # broker call, with a deterministic idempotency key, so concurrent
        # monitor runs can never submit duplicate T1 sells.
        if not pos.t1_hit and ltp >= pos.target_1:
            async with acquire_position_lock(user_id, pos.id) as acquired:
                if acquired:
                    cas = await db.execute(
                        update(DeliveryPosition)
                        .where(
                            DeliveryPosition.id == pos.id,
                            DeliveryPosition.status == "OPEN",
                            DeliveryPosition.t1_hit.is_(False),
                        )
                        .values(t1_hit=True)
                    )
                    if (cas.rowcount or 0) == 1:
                        await db.commit()
                        pos.t1_hit = True
                        if pos.qty >= 2:
                            half_qty = pos.qty // 2
                            try:
                                exit_id = await self._submit_exit_order(
                                    db,
                                    pos,
                                    qty=half_qty,
                                    price=ltp,
                                    idempotency_key=f"del-sell-t1-{pos.id}",
                                )
                            except ValidationError:
                                # Definite broker rejection: re-arm T1 now.
                                await db.execute(
                                    update(DeliveryPosition)
                                    .where(DeliveryPosition.id == pos.id)
                                    .values(t1_hit=False)
                                )
                                await db.commit()
                                pos.t1_hit = False
                                raise
                            # BrokerError (uncertain) keeps t1_hit claimed;
                            # the reconciler re-arms on a terminal rejection.
                            if pos.mode == "LIVE":
                                pos.exit_order_id = exit_id
                            else:
                                partial_pnl = ((ltp - pos.avg_price) * Decimal(half_qty)).quantize(Decimal("0.01"))
                                pos.realized_pnl = (pos.realized_pnl + partial_pnl).quantize(Decimal("0.01"))
                                pos.qty = pos.qty - half_qty
                        await self.notifier.emit(
                            db,
                            user_id=user_id,
                            event_type=NotificationType.TARGET_REACHED,
                            severity="INFO",
                            title=f"Delivery T1 Booked: {pos.symbol}",
                            message=(
                                f"{pos.symbol} hit T1 ₹{pos.target_1}. "
                                f"Trailing SL moved to breakeven ₹{pos.avg_price}"
                            ),
                            dedup_key=f"delivery-t1-{pos.id}",
                        )

        # 4. Ratchet Trailing SL
        new_sl, _ = DeliveryRiskManager.update_trailing_stop(
            entry_price=float(pos.avg_price),
            current_price=float(ltp),
            current_trailing_sl=float(pos.trailing_sl),
            target_1=float(pos.target_1),
            atr14=float(pos.atr_14),
            horizon=DeliveryHorizon(pos.horizon),
        )
        pos.trailing_sl = _dec(new_sl)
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
                "qty": pos.qty,
            }
        )
        await db.commit()
        return 1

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

    @staticmethod
    async def get_delivery_settings(user_id: uuid.UUID) -> dict[str, Any]:
        defaults = {
            "capital_inr": 500_000.0,
            "max_sector_pct": 35.0,
            "max_deployed_pct": 85.0,
            "auto_trade_paper": False,
        }
        cached = await shared_cache.get_json(f"delivery:prefs:{user_id}")
        if isinstance(cached, dict):
            return {
                "capital_inr": float(cached.get("capital_inr", defaults["capital_inr"])),
                "max_sector_pct": float(cached.get("max_sector_pct", defaults["max_sector_pct"])),
                "max_deployed_pct": float(cached.get("max_deployed_pct", defaults["max_deployed_pct"])),
                "auto_trade_paper": bool(cached.get("auto_trade_paper", defaults["auto_trade_paper"])),
            }
        return defaults

    @staticmethod
    async def update_delivery_settings(
        user_id: uuid.UUID,
        *,
        capital_inr: float,
        max_sector_pct: float,
        max_deployed_pct: float,
        auto_trade_paper: bool,
    ) -> dict[str, Any]:
        clean = {
            "capital_inr": round(max(10_000.0, float(capital_inr)), 2),
            "max_sector_pct": round(max(10.0, min(100.0, float(max_sector_pct))), 1),
            "max_deployed_pct": round(max(20.0, min(100.0, float(max_deployed_pct))), 1),
            "auto_trade_paper": bool(auto_trade_paper),
        }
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
        prefs = await self.get_delivery_settings(user_id)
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
