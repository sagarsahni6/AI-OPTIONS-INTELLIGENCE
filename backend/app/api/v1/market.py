from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import cross_check_broker_quotes, get_broker_adapter, get_secondary_quote_adapter
from app.core.cache import shared_cache
from app.core.config import UserRole
from app.core.exceptions import NotFoundError, SafetyViolationError, ValidationError
from app.core.logging import get_logger
from app.core.time_utils import IST, utc_now
from app.database.session import get_db_session
from app.market_data.backfill import backfill_historical_candles
from app.market_data.corporate_actions import apply_pending_corporate_actions, upsert_corporate_action
from app.market_data.ingestion.service import MarketDataService
from app.market_data.quality.scoring import compute_symbol_data_quality
from app.market_data.recorder import get_recorded_history_stats, record_market_history_snapshot
from app.models.market import CorporateAction, Instrument, InstrumentExpiry
from app.models.user import User
from app.risk.kill_switch import get_or_create_risk_profile
from app.schemas.market import (
    CandleItem,
    CandleSeriesResponse,
    IndexQuoteItem,
    InstrumentItem,
    SyncInstrumentsResponse,
)
from app.strategies.gamma_blast import evaluate_gamma_blast, rank_symbols_by_expiry_dte

router = APIRouter(prefix="/market", tags=["Market"])


class CreateCorporateActionRequest(BaseModel):
    underlying_name: str = Field(min_length=2, max_length=64)
    action_type: str = Field(pattern=r"^(SPLIT|BONUS|DIVIDEND|RIGHTS)$")
    ex_date: date
    ratio_numerator: Decimal = Field(gt=Decimal("0"))
    ratio_denominator: Decimal = Field(gt=Decimal("0"))
    adjustment_factor: Decimal | None = Field(default=None, gt=Decimal("0"))
    notes: str | None = Field(default=None, max_length=255)


def _service() -> MarketDataService:
    return MarketDataService(get_broker_adapter())


@router.post("/instruments/sync", response_model=SyncInstrumentsResponse)
async def sync_instruments(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> SyncInstrumentsResponse:
    svc = _service()
    count = await svc.sync_instruments(db)
    await record_audit_log(
        db,
        action="INSTRUMENTS_SYNCED",
        resource_type="instrument",
        actor_user_id=current_user.id,
        details={"synced_count": count, "adapter": svc.broker.adapter_name},
    )
    await db.commit()
    return SyncInstrumentsResponse(synced_count=count, adapter=svc.broker.adapter_name)


@router.get("/history/stats")
async def get_history_recording_stats(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await get_recorded_history_stats(db)


@router.post("/history/record-now")
async def trigger_history_recording_now(
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await record_market_history_snapshot(db, get_broker_adapter())


@router.post("/history/backfill")
async def trigger_historical_backfill(
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    lookback_days: int = Query(default=30, ge=1, le=365),
) -> dict[str, Any]:
    return await backfill_historical_candles(db, get_broker_adapter(), lookback_days=lookback_days)


@router.get("/quality/{symbol}")
async def get_symbol_data_quality(
    symbol: str,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    svc = _service()
    inst = await svc.get_instrument(db, symbol)
    quote = await svc.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
    dq = await compute_symbol_data_quality(db, instrument=inst, symbol=inst.trading_symbol, quote=quote)
    return dq.to_dict()


@router.get("/corporate-actions")
async def list_corporate_actions(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    stmt = select(CorporateAction).order_by(desc(CorporateAction.ex_date))
    if underlying:
        stmt = stmt.where(CorporateAction.underlying_name == underlying.strip().upper())
    rows = (await db.scalars(stmt.limit(100))).all()
    return [
        {
            "id": str(r.id),
            "underlying_name": r.underlying_name,
            "action_type": r.action_type,
            "ex_date": r.ex_date.isoformat(),
            "ratio_numerator": str(r.ratio_numerator),
            "ratio_denominator": str(r.ratio_denominator),
            "adjustment_factor": str(r.adjustment_factor),
            "applied": r.applied,
            "notes": r.notes,
        }
        for r in rows
    ]


@router.post("/corporate-actions")
async def create_and_apply_corporate_action(
    payload: CreateCorporateActionRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = await upsert_corporate_action(
        db,
        underlying_name=payload.underlying_name,
        action_type=payload.action_type,
        ex_date=payload.ex_date,
        ratio_numerator=payload.ratio_numerator,
        ratio_denominator=payload.ratio_denominator,
        adjustment_factor=payload.adjustment_factor,
        notes=payload.notes,
    )
    apply_res = await apply_pending_corporate_actions(db, underlying_name=row.underlying_name)
    await record_audit_log(
        db,
        action="CORPORATE_ACTION_RECORDED",
        resource_type="corporate_action",
        actor_user_id=current_user.id,
        resource_id=str(row.id),
        details={"underlying_name": row.underlying_name, "ex_date": row.ex_date.isoformat(), **apply_res},
    )
    await db.commit()
    return {
        "id": str(row.id),
        "underlying_name": row.underlying_name,
        "action_type": row.action_type,
        "ex_date": row.ex_date.isoformat(),
        "adjustment_factor": str(row.adjustment_factor),
        **apply_res,
    }


@router.get("/indices", response_model=list[IndexQuoteItem])
async def get_indices(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[IndexQuoteItem]:
    rows = await _service().get_indices_quotes(db)
    return [IndexQuoteItem(**r) for r in rows]


@router.get("/instruments", response_model=list[InstrumentItem])
async def list_instruments(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str | None = Query(default=None),
    instrument_type: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[InstrumentItem]:
    svc = _service()
    await svc.ensure_instruments_synced(db)
    stmt = select(Instrument).where(Instrument.is_active.is_(True))
    if underlying:
        stmt = stmt.where(Instrument.underlying_name == underlying.strip().upper())
    if instrument_type:
        stmt = stmt.where(Instrument.instrument_type == instrument_type.strip().upper())
    rows = (await db.scalars(stmt.order_by(Instrument.trading_symbol).offset(offset).limit(limit))).all()
    return [
        InstrumentItem(
            id=str(r.id),
            exchange=r.exchange,
            token=r.token,
            trading_symbol=r.trading_symbol,
            underlying_name=r.underlying_name,
            instrument_type=r.instrument_type,
            option_type=r.option_type,
            expiry_date=r.expiry_date,
            strike_price=r.strike_price,
            lot_size=r.lot_size,
            tick_size=r.tick_size,
            freeze_quantity=r.freeze_quantity,
            is_eligible_fno=r.is_eligible_fno,
        )
        for r in rows
    ]


@router.get("/instruments/{symbol}", response_model=InstrumentItem)
async def get_instrument_by_symbol(
    symbol: str,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> InstrumentItem:
    r = await _service().get_instrument(db, symbol)
    return InstrumentItem(
        id=str(r.id),
        exchange=r.exchange,
        token=r.token,
        trading_symbol=r.trading_symbol,
        underlying_name=r.underlying_name,
        instrument_type=r.instrument_type,
        option_type=r.option_type,
        expiry_date=r.expiry_date,
        strike_price=r.strike_price,
        lot_size=r.lot_size,
        tick_size=r.tick_size,
        freeze_quantity=r.freeze_quantity,
        is_eligible_fno=r.is_eligible_fno,
    )


@router.get("/candles", response_model=CandleSeriesResponse)
async def get_candles(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
    timeframe: str = Query(default="5m"),
    limit: int = Query(default=100, ge=10, le=500),
    before: datetime | None = Query(
        default=None, description="ISO cursor: bars strictly before this time (scroll-back)"
    ),
) -> CandleSeriesResponse:
    svc = _service()
    if before is not None:
        inst, candles, has_more = await svc.get_candles_before(
            db, symbol, timeframe=timeframe, limit=limit, before=before
        )
    else:
        inst, candles = await svc.get_candles(db, symbol, timeframe=timeframe, limit=limit)
        # A full page implies older history may exist (scroll-back probe
        # returns the authoritative has_more); a short page is the end.
        has_more = len(candles) >= limit
    return CandleSeriesResponse(
        trading_symbol=inst.trading_symbol,
        underlying_name=inst.underlying_name,
        exchange=inst.exchange,
        token=inst.token,
        timeframe=timeframe,
        has_more=has_more,
        candles=[
            CandleItem(
                candle_ts_utc=c.candle_ts_utc,
                open_price=c.open_price,
                high_price=c.high_price,
                low_price=c.low_price,
                close_price=c.close_price,
                volume=c.volume,
                open_interest=c.open_interest,
                provenance=c.provenance.value,
            )
            for c in candles
        ],
    )


@router.get("/quotes")
async def get_quotes(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
) -> dict[str, Any]:
    return await _service().get_quote_for_symbol(db, symbol)


@router.get("/watchlist")
async def get_watchlist(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    return await _service().get_watchlist(db)


@router.get("/options/chain")
async def get_option_chain(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str = Query(default="NIFTY"),
    expiry_date: date | None = Query(default=None),
) -> dict[str, Any]:
    analytics = AnalyticsService(get_broker_adapter())
    chain = await analytics.get_enriched_option_chain(db, underlying, expiry_date=expiry_date)
    try:
        regime, ind = await asyncio.wait_for(
            analytics.get_market_regime(db, underlying, timeframe="5m"),
            timeout=4.0,
        )
        chain = {
            **chain,
            "gamma_blast": evaluate_gamma_blast(
                chain=chain,
                indicators=ind,
                market_regime=regime.regime,
                direction=regime.bias,
            ),
        }
    except Exception:
        pass
    return chain


@router.get("/options/contract")
async def get_option_contract(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(...),
) -> dict[str, Any]:
    svc = _service()
    inst = await svc.get_instrument(db, symbol)
    quote = await svc.get_quote_for_symbol(db, inst.trading_symbol)
    return {
        "instrument": InstrumentItem(
            id=str(inst.id),
            exchange=inst.exchange,
            token=inst.token,
            trading_symbol=inst.trading_symbol,
            underlying_name=inst.underlying_name,
            instrument_type=inst.instrument_type,
            option_type=inst.option_type,
            expiry_date=inst.expiry_date,
            strike_price=inst.strike_price,
            lot_size=inst.lot_size,
            tick_size=inst.tick_size,
            freeze_quantity=inst.freeze_quantity,
            is_eligible_fno=inst.is_eligible_fno,
        ).model_dump(mode="json"),
        "quote": quote,
    }


@router.get("/screener")
async def scan_options_and_multi_asset_screener(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbols: str | None = Query(default=None, description="Comma-separated underlyings (default: top F&O universe)"),
    timeframe: str = Query(default="5m"),
    asset_class: str = Query(default="ALL", pattern=r"^(ALL|OPTIONS|FUTURES|EQUITY)$"),
) -> dict[str, Any]:
    """Deterministic multi-asset opportunity scanner across underlyings, OI buildup, MTF, and defined-risk setups."""
    from app.strategies.engine import StrategyEngine

    broker = get_broker_adapter()
    adapter = getattr(broker, "adapter_name", "mock")
    mkt = MarketDataService(broker)
    strat_engine = StrategyEngine(broker)
    await mkt.ensure_instruments_synced(db)

    if symbols:
        target_symbols = [s.strip().upper() for s in symbols.split(",") if s.strip()][:12]
    else:
        ordered = ["NIFTY", "BANKNIFTY", "FINNIFTY", "RELIANCE", "TCS"]
        active_spot = set(
            (
                await db.scalars(
                    select(Instrument.underlying_name)
                    .where(
                        Instrument.underlying_name.in_(ordered),
                        Instrument.instrument_type.in_(["INDEX", "EQ"]),
                        Instrument.is_active.is_(True),
                    )
                    .distinct()
                )
            ).all()
        )
        active_opt_underlyings = set(
            (
                await db.scalars(
                    select(InstrumentExpiry.underlying_name)
                    .where(
                        InstrumentExpiry.underlying_name.in_(ordered),
                        InstrumentExpiry.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                        InstrumentExpiry.is_active.is_(True),
                    )
                    .distinct()
                )
            ).all()
        )
        target_symbols = [s for s in ordered if s in active_spot and s in active_opt_underlyings]
        if len(target_symbols) < 5:
            extra_rows = (
                await db.scalars(
                    select(Instrument.underlying_name)
                    .where(
                        Instrument.instrument_type.in_(["INDEX", "EQ"]),
                        Instrument.is_eligible_fno.is_(True),
                        Instrument.is_active.is_(True),
                        Instrument.underlying_name.notin_(ordered),
                        ~Instrument.underlying_name.contains("TEST"),
                    )
                    .distinct()
                    .order_by(Instrument.underlying_name)
                    .limit(12)
                )
            ).all()
            for sym_candidate in extra_rows:
                has_exp = await db.scalar(
                    select(InstrumentExpiry.id)
                    .where(
                        InstrumentExpiry.underlying_name == sym_candidate,
                        InstrumentExpiry.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                        InstrumentExpiry.is_active.is_(True),
                    )
                    .limit(1)
                )
                if has_exp is not None:
                    target_symbols.append(sym_candidate)
                if len(target_symbols) >= 8:
                    break

    today_ist = utc_now().astimezone(IST).date()
    exp_rows_scr = (
        await db.execute(
            select(InstrumentExpiry.underlying_name, func.min(InstrumentExpiry.expiry_date))
            .where(
                InstrumentExpiry.underlying_name.in_(target_symbols),
                InstrumentExpiry.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                InstrumentExpiry.is_active.is_(True),
                InstrumentExpiry.expiry_date >= today_ist,
            )
            .group_by(InstrumentExpiry.underlying_name)
        )
    ).all()
    target_symbols = rank_symbols_by_expiry_dte(
        target_symbols,
        {str(u).upper(): exp_dt for u, exp_dt in exp_rows_scr if exp_dt is not None},
        today_ist=today_ist,
    )

    profile = await get_or_create_risk_profile(db, current_user.id)
    cache_key = f"mkt:screener:{adapter}:{current_user.id}:{asset_class}:{timeframe}:{','.join(target_symbols)}"
    cached_resp = await shared_cache.get_json(cache_key)
    if isinstance(cached_resp, dict) and "items" in cached_resp:
        return cached_resp

    results: list[dict[str, Any]] = []
    for sym in target_symbols:
        try:
            strat_res = await strat_engine.generate_candidates(
                db,
                underlying=sym,
                timeframe=timeframe,
                capital_inr=profile.capital_inr,
                user_id=current_user.id,
                risk_pct=min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct),
                asset_filter=asset_class,
                use_fast_cost_estimate=True,
            )
            snap = strat_res.get("market_snapshot") or {}
            cands = strat_res.get("candidates") or []
            top_cand = next((c for c in cands if c.get("status") == "CANDIDATE" and c.get("capital_feasible")), None)
            if top_cand is None:
                top_cand = cands[0] if cands else None

            mtf_score = int(snap.get("mtf_alignment_score") or 0)
            base_score = float(top_cand["quality_score"]) if top_cand else 40.0
            composite_score = round(min(100.0, max(0.0, base_score + abs(mtf_score) * 0.08)), 2)

            results.append(
                {
                    "underlying_name": sym,
                    "spot_price": snap.get("spot_price") or strat_res.get("spot_price"),
                    "regime": snap.get("regime") or strat_res.get("market_regime"),
                    "bias": snap.get("bias") or strat_res.get("bias"),
                    "mtf_alignment_score": mtf_score,
                    "mtf_bias": snap.get("mtf_bias"),
                    "pcr_oi": snap.get("pcr_oi"),
                    "atm_iv_pct": snap.get("atm_iv_pct"),
                    "hv_20_pct": snap.get("hv_20_pct"),
                    "oi_dominant_positioning": snap.get("oi_dominant_positioning"),
                    "order_flow_pressure": snap.get("order_flow_pressure"),
                    "volume_profile": snap.get("volume_profile"),
                    "top_strategy": top_cand["strategy_code"] if top_cand else None,
                    "top_asset_class": top_cand.get("asset_class") if top_cand else None,
                    "top_holding_mode": top_cand.get("holding_mode") if top_cand else None,
                    "top_reward_to_risk": top_cand.get("reward_to_risk") if top_cand else None,
                    "top_max_loss_inr": top_cand.get("max_loss_per_lot_inr") if top_cand else None,
                    "capital_feasible": bool(top_cand.get("capital_feasible")) if top_cand else False,
                    "gamma_blast": strat_res.get("gamma_blast"),
                    "composite_score": composite_score,
                    "status": top_cand.get("status") if top_cand else "WAIT",
                    "provenance": snap.get("provenance"),
                }
            )
        except Exception as exc:
            get_logger(__name__).warning("screener_symbol_failed", symbol=sym, error=str(exc))
            continue

    results.sort(key=lambda r: float(r["composite_score"]), reverse=True)
    await db.commit()
    resp_payload = {"count": len(results), "asset_class": asset_class, "timeframe": timeframe, "items": results}
    await shared_cache.set_json(cache_key, resp_payload, ttl_seconds=15)
    return resp_payload


@router.get("/quote-crosscheck")
async def get_broker_quote_crosscheck(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
) -> dict[str, Any]:
    svc = _service()
    inst = await svc.get_instrument(db, symbol)
    primary = get_broker_adapter()
    secondary = get_secondary_quote_adapter()
    if secondary is None:
        raise SafetyViolationError(
            "Secondary quote broker is not configured for dual-feed cross-check.",
            code="SECONDARY_BROKER_UNCONFIGURED",
        )
    return await cross_check_broker_quotes(
        primary,
        secondary,
        exchange=inst.exchange,
        token=inst.token,
        trading_symbol=inst.trading_symbol,
    )


# ------------------------------------------------------- live chart advance
# Tier A/B/C + next-candle endpoints (plan 2026-12-24).  All read-only
# except per-user prefs/drawings and prediction generation; nothing here
# places orders or feeds execution/EV/risk/sizing.


@router.get("/indicators")
async def get_indicator_series(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
    timeframe: str = Query(default="5m"),
    limit: int = Query(default=200, ge=10, le=500),
    set: str | None = Query(default=None, description="e.g. ema:9,ema:20,rsi:14,macd:12:26:9,vwap_bands:1:2"),
) -> dict[str, Any]:
    from app.indicators.series import compute_indicator_series, parse_indicator_set, warmup_bars

    specs = parse_indicator_set(set)
    svc = _service()
    # Warm-up window longer than displayed so EMA/MACD/RSI values at the
    # left edge are already converged.
    fetch_limit = min(1000, limit + warmup_bars(specs))
    inst, candles = await svc.get_candles(db, symbol, timeframe=timeframe, limit=fetch_limit)
    candles = await svc.attach_index_futures_proxy(db, inst, candles, timeframe)
    series = compute_indicator_series(candles, specs, display_limit=limit)
    return {
        "symbol": inst.underlying_name,
        "trading_symbol": inst.trading_symbol,
        "timeframe": timeframe,
        "as_of": candles[-1].candle_ts_utc.isoformat() if candles else None,
        "candle_count": min(len(candles), limit),
        "warmup_candles": max(0, len(candles) - limit),
        "series": series,
        "provenance": candles[-1].provenance.value if candles else "UNAVAILABLE",
    }


class ChartPrefsRequest(BaseModel):
    prefs: dict[str, Any] = Field(default_factory=dict)


@router.get("/chart-prefs")
async def get_chart_prefs(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    from app.models.chart import ChartPrefs

    row = await db.scalar(select(ChartPrefs).where(ChartPrefs.user_id == current_user.id))
    return {"prefs": row.prefs if row is not None else {}, "exists": row is not None}


@router.put("/chart-prefs")
async def put_chart_prefs(
    payload: ChartPrefsRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    from app.models.chart import ChartPrefs

    if len(str(payload.prefs)) > 65536:
        raise ValidationError("Chart prefs payload too large", code="PREFS_TOO_LARGE")
    row = await db.scalar(select(ChartPrefs).where(ChartPrefs.user_id == current_user.id))
    if row is None:
        row = ChartPrefs(user_id=current_user.id, prefs=payload.prefs)
        db.add(row)
    else:
        row.prefs = payload.prefs
    await db.commit()
    return {"prefs": row.prefs, "exists": True}


_DRAWING_KINDS = {"trendline": 2, "hline": 1, "fibonacci": 2, "rectangle": 2}
_FIB_LEVELS = [0.0, 0.236, 0.382, 0.5, 0.618, 0.786, 1.0]


class DrawingPoint(BaseModel):
    time: str
    price: float = Field(gt=0)


class DrawingRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=64)
    timeframe: str = Field(min_length=1, max_length=16)
    kind: str
    points: list[DrawingPoint]
    style: dict[str, Any] | None = None


def _validate_drawing(payload: DrawingRequest) -> None:
    if payload.kind not in _DRAWING_KINDS:
        raise ValidationError(f"Drawing kind must be one of {sorted(_DRAWING_KINDS)}", code="INVALID_DRAWING_KIND")
    expected = _DRAWING_KINDS[payload.kind]
    if len(payload.points) != expected:
        raise ValidationError(
            f"{payload.kind} requires exactly {expected} point(s), got {len(payload.points)}",
            code="INVALID_DRAWING_POINTS",
        )
    for point in payload.points:
        try:
            datetime.fromisoformat(point.time.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValidationError(f"Invalid point time '{point.time}'", code="INVALID_DRAWING_POINTS") from exc


def _drawing_payload(row: Any) -> dict[str, Any]:
    payload = {
        "id": str(row.id),
        "symbol": row.symbol,
        "timeframe": row.timeframe,
        "kind": row.kind,
        "points": row.points,
        "style": row.style or {},
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    if row.kind == "fibonacci" and len(row.points or []) == 2:
        p0, p1 = float(row.points[0]["price"]), float(row.points[1]["price"])
        payload["fib_levels"] = [{"level": level, "price": round(p0 + (p1 - p0) * level, 2)} for level in _FIB_LEVELS]
    return payload


@router.get("/drawings")
async def list_drawings(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
    timeframe: str = Query(default="5m"),
) -> dict[str, Any]:
    from app.models.chart import ChartDrawing

    rows = (
        await db.scalars(
            select(ChartDrawing)
            .where(
                ChartDrawing.user_id == current_user.id,
                ChartDrawing.symbol == symbol.strip().upper(),
                ChartDrawing.timeframe == timeframe,
            )
            .order_by(ChartDrawing.created_at.asc())
        )
    ).all()
    return {"drawings": [_drawing_payload(r) for r in rows]}


@router.post("/drawings", status_code=201)
async def create_drawing(
    payload: DrawingRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    from app.models.chart import ChartDrawing

    _validate_drawing(payload)
    row = ChartDrawing(
        user_id=current_user.id,
        symbol=payload.symbol.strip().upper(),
        timeframe=payload.timeframe,
        kind=payload.kind,
        points=[p.model_dump() for p in payload.points],
        style=payload.style or {},
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _drawing_payload(row)


async def _owned_drawing(db: AsyncSession, user_id: uuid.UUID, drawing_id: uuid.UUID) -> Any:
    from app.models.chart import ChartDrawing

    row = await db.scalar(select(ChartDrawing).where(ChartDrawing.id == drawing_id))
    # Cross-user access is indistinguishable from absence (404, no leak).
    if row is None or row.user_id != user_id:
        raise NotFoundError("drawing", str(drawing_id))
    return row


@router.put("/drawings/{drawing_id}")
async def update_drawing(
    drawing_id: uuid.UUID,
    payload: DrawingRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    _validate_drawing(payload)
    row = await _owned_drawing(db, current_user.id, drawing_id)
    row.symbol = payload.symbol.strip().upper()
    row.timeframe = payload.timeframe
    row.kind = payload.kind
    row.points = [p.model_dump() for p in payload.points]
    row.style = payload.style or {}
    await db.commit()
    await db.refresh(row)
    return _drawing_payload(row)


@router.delete("/drawings/{drawing_id}")
async def delete_drawing(
    drawing_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = await _owned_drawing(db, current_user.id, drawing_id)
    await db.delete(row)
    await db.commit()
    return {"deleted": True, "id": str(drawing_id)}


@router.get("/chart-overlays")
async def get_chart_overlays(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
) -> dict[str, Any]:
    from app.market_data.chart_service import chart_overlays

    return await chart_overlays(db, get_broker_adapter(), user_id=current_user.id, symbol=symbol)


@router.get("/breadth")
async def get_breadth(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    from app.market_data.chart_service import breadth_panel

    return await breadth_panel(db, get_broker_adapter())


@router.get("/movers")
async def get_movers(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    from app.market_data.chart_service import movers_panel

    return await movers_panel(db, get_broker_adapter())


@router.get("/vix")
async def get_vix(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    from app.market_data.chart_service import vix_panel

    return await vix_panel(db, get_broker_adapter())


@router.get("/fii-dii")
async def get_fii_dii(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    from app.market_data.chart_service import fii_dii_panel

    return await fii_dii_panel(db)


@router.get("/events/upcoming")
async def get_upcoming_events(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=20, ge=1, le=50),
) -> dict[str, Any]:
    from app.market_data.chart_service import upcoming_events

    return await upcoming_events(db, limit=limit)


@router.get("/strike-candles")
async def get_strike_candles(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str = Query(default="NIFTY"),
    expiry: date = Query(...),
    strike: Decimal = Query(...),
    option_type: str = Query(..., pattern=r"^(CE|PE)$"),
    timeframe: str = Query(default="5m"),
    limit: int = Query(default=200, ge=10, le=500),
) -> dict[str, Any]:
    from app.market_data.chart_service import strike_candles

    if timeframe not in {"1m", "3m", "5m", "15m", "30m", "60m"}:
        raise ValidationError(f"Unsupported strike timeframe '{timeframe}'", code="INVALID_TIMEFRAME")
    return await strike_candles(
        db,
        underlying=underlying,
        expiry=expiry,
        strike=strike,
        option_type=option_type,
        timeframe=timeframe,
        limit=limit,
    )


@router.get("/strike-ladder")
async def get_strike_ladder(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str = Query(default="NIFTY"),
    expiry: date | None = Query(default=None),
    radius: int = Query(default=10, ge=3, le=25),
) -> dict[str, Any]:
    from app.market_data.chart_service import strike_ladder

    return await strike_ladder(db, get_broker_adapter(), underlying=underlying, expiry=expiry, radius=radius)


class NextCandleGenerateRequest(BaseModel):
    symbol: str = "NIFTY"
    timeframe: str = "5m"


@router.get("/next-candle")
async def get_next_candle(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
    timeframe: str = Query(default="5m"),
) -> dict[str, Any]:
    from app.market_data.next_candle import (
        generate_prediction,
        latest_prediction,
        prediction_payload,
        score_pending,
        track_record,
        validate_symbol_timeframe,
    )

    sym, tf = validate_symbol_timeframe(symbol, timeframe)
    broker = get_broker_adapter()
    await score_pending(db, broker)
    row = await latest_prediction(db, sym, tf)
    # Lazy generation when the scheduler has not produced the upcoming
    # prediction yet (immutability is preserved by the unique target row).
    if row is None or row.status == "SCORED":
        try:
            row = await generate_prediction(db, broker, sym, tf)
        except Exception as exc:
            get_logger(__name__).info("next_candle_lazy_generate_failed", symbol=sym, error=str(exc))
    record = await track_record(db, sym, tf)
    return {
        "symbol": sym,
        "timeframe": tf,
        "prediction": prediction_payload(row) if row is not None and row.status != "REFUSED" else None,
        "status": row.status if row is not None else "UNAVAILABLE",
        "refusal_reason": row.refusal_reason if row is not None else "No prediction generated yet",
        "track_record": record,
        "never_auto_trades": True,
    }


@router.post("/next-candle/generate")
async def generate_next_candle(
    payload: NextCandleGenerateRequest,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    from app.market_data.next_candle import generate_prediction, prediction_payload, track_record

    row = await generate_prediction(db, get_broker_adapter(), payload.symbol, payload.timeframe)
    return {
        "prediction": prediction_payload(row) if row.status != "REFUSED" else None,
        "status": row.status,
        "refusal_reason": row.refusal_reason,
        "track_record": await track_record(db, row.symbol, row.timeframe),
        "never_auto_trades": True,
    }


@router.get("/next-candle/history")
async def get_next_candle_history(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
    timeframe: str = Query(default="5m"),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    from app.market_data.next_candle import prediction_payload, validate_symbol_timeframe
    from app.models.chart import NextCandlePrediction

    sym, tf = validate_symbol_timeframe(symbol, timeframe)
    rows = (
        await db.scalars(
            select(NextCandlePrediction)
            .where(
                NextCandlePrediction.symbol == sym,
                NextCandlePrediction.timeframe == tf,
                NextCandlePrediction.status == "SCORED",
            )
            .order_by(desc(NextCandlePrediction.target_candle_start))
            .limit(limit)
        )
    ).all()
    return {
        "symbol": sym,
        "timeframe": tf,
        "count": len(rows),
        "predictions": [prediction_payload(r) for r in reversed(rows)],
    }


@router.post("/next-candle/train")
async def train_next_candle(
    payload: NextCandleGenerateRequest,
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Phase 4 walk-forward training; INSUFFICIENT_HISTORY keeps v1 active."""
    from app.market_data.next_candle import train_ml_model

    return await train_ml_model(db, get_broker_adapter(), payload.symbol, payload.timeframe)


@router.post("/history/extend-depth")
async def trigger_history_depth_extension(
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    max_chunks_per_pair: int = Query(default=3, ge=1, le=10),
) -> dict[str, Any]:
    from app.market_data.backfill import extend_intraday_history_depth

    return await extend_intraday_history_depth(db, get_broker_adapter(), max_chunks_per_pair=max_chunks_per_pair)
