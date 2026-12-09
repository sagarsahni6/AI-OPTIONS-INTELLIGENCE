from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.cache import shared_cache
from app.core.config import UserRole
from app.core.logging import get_logger
from app.core.time_utils import IST, utc_now
from app.database.session import get_db_session
from app.market_data.ingestion.service import MarketDataService
from app.market_data.recorder import get_recorded_history_stats, record_market_history_snapshot
from app.models.market import Instrument, InstrumentExpiry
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
) -> CandleSeriesResponse:
    inst, candles = await _service().get_candles(db, symbol, timeframe=timeframe, limit=limit)
    return CandleSeriesResponse(
        trading_symbol=inst.trading_symbol,
        underlying_name=inst.underlying_name,
        exchange=inst.exchange,
        token=inst.token,
        timeframe=timeframe,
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
        regime, ind = await analytics.get_market_regime(db, underlying, timeframe="5m")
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
