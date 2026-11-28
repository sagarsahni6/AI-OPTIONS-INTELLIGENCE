from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.database.session import get_db_session
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument
from app.models.user import User
from app.schemas.market import (
    CandleItem,
    CandleSeriesResponse,
    IndexQuoteItem,
    InstrumentItem,
    SyncInstrumentsResponse,
)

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
    return await AnalyticsService(get_broker_adapter()).get_enriched_option_chain(
        db, underlying, expiry_date=expiry_date
    )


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
