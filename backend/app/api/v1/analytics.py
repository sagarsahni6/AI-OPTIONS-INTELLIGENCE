from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.analytics.slippage import build_weekly_slippage_report
from app.auth.dependencies import get_current_user
from app.brokers.factory import get_broker_adapter
from app.database.session import get_db_session
from app.models.user import User

router = APIRouter(prefix="/analytics", tags=["Analytics"])


def _svc() -> AnalyticsService:
    return AnalyticsService(get_broker_adapter())


@router.get("/indicators")
async def get_indicators(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
    timeframe: str = Query(default="5m"),
    limit: int = Query(default=120, ge=20, le=500),
) -> dict[str, Any]:
    trading_symbol, b = await _svc().get_indicators(db, symbol, timeframe=timeframe, limit=limit)
    return {
        "trading_symbol": trading_symbol,
        "timeframe": b.timeframe,
        "candle_count": b.candle_count,
        "latest_ts_utc": b.latest_ts_utc.isoformat() if b.latest_ts_utc else None,
        "latest_close": str(b.latest_close) if b.latest_close is not None else None,
        "ema_9": str(b.ema_9) if b.ema_9 is not None else None,
        "ema_20": str(b.ema_20) if b.ema_20 is not None else None,
        "ema_50": str(b.ema_50) if b.ema_50 is not None else None,
        "vwap": str(b.vwap) if b.vwap is not None else None,
        "rsi_14": str(b.rsi_14) if b.rsi_14 is not None else None,
        "macd": str(b.macd) if b.macd is not None else None,
        "macd_signal": str(b.macd_signal) if b.macd_signal is not None else None,
        "macd_histogram": str(b.macd_histogram) if b.macd_histogram is not None else None,
        "atr_14": str(b.atr_14) if b.atr_14 is not None else None,
        "adx_14": str(b.adx_14) if b.adx_14 is not None else None,
        "bb_upper": str(b.bb_upper) if b.bb_upper is not None else None,
        "bb_middle": str(b.bb_middle) if b.bb_middle is not None else None,
        "bb_lower": str(b.bb_lower) if b.bb_lower is not None else None,
        "volume_ratio": str(b.volume_ratio) if b.volume_ratio is not None else None,
        "support_levels": [str(x) for x in b.support_levels],
        "resistance_levels": [str(x) for x in b.resistance_levels],
        "breakout_signal": b.breakout_signal,
        "supertrend": str(b.supertrend) if b.supertrend is not None else None,
        "supertrend_direction": b.supertrend_direction,
        "vwap_upper_1sd": str(b.vwap_upper_1sd) if b.vwap_upper_1sd is not None else None,
        "vwap_lower_1sd": str(b.vwap_lower_1sd) if b.vwap_lower_1sd is not None else None,
        "cpr": b.cpr,
        "orb": b.orb,
        "volume_profile": b.volume_profile,
        "series": b.series,
        "signal_bars_mode": b.signal_bars_mode,
        "forming_bar_excluded": b.forming_bar_excluded,
        "forming_bar": b.forming_bar,
    }


@router.get("/mtf-confluence")
async def get_mtf_confluence(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
) -> dict[str, Any]:
    return await _svc().get_mtf_confluence(db, symbol)


@router.get("/sectors")
async def get_sector_correlation(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _svc().get_sector_correlation(db)


@router.get("/greeks")
async def get_greeks(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str = Query(default="NIFTY"),
    expiry_date: date | None = Query(default=None),
    strike_price: Decimal | None = Query(default=None),
) -> dict[str, Any]:
    return await _svc().get_greeks(db, underlying, expiry_date=expiry_date, strike_price=strike_price)


@router.get("/volatility")
async def get_volatility(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str = Query(default="NIFTY"),
    expiry_date: date | None = Query(default=None),
) -> dict[str, Any]:
    return await _svc().get_volatility(db, underlying, expiry_date=expiry_date)


@router.get("/volatility/history")
async def get_volatility_history(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
    days: int = Query(default=30, ge=1, le=365),
) -> dict[str, Any]:
    return await _svc().get_volatility_history(db, symbol, days=days)


@router.get("/market-regime")
async def get_market_regime(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
    timeframe: str = Query(default="5m"),
) -> dict[str, Any]:
    regime, indicators = await _svc().get_market_regime(db, symbol, timeframe=timeframe)
    return {
        "symbol": symbol.upper(),
        "timeframe": timeframe,
        "regime": regime.regime,
        "bias": regime.bias,
        "trend_strength": str(regime.trend_strength),
        "volatility_regime": regime.volatility_regime,
        "supporting_evidence": regime.supporting_evidence,
        "invalidating_conditions": regime.invalidating_conditions,
        "latest_close": str(indicators.latest_close) if indicators.latest_close is not None else None,
    }


@router.get("/liquidity")
async def get_liquidity(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    symbol: str = Query(default="NIFTY"),
) -> dict[str, Any]:
    return await _svc().get_liquidity(db, symbol)


@router.get("/slippage-weekly")
async def get_weekly_slippage_analytics(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    days: int = Query(default=7, ge=1, le=90),
) -> dict[str, Any]:
    return await build_weekly_slippage_report(db, user_id=current_user.id, days=days)
