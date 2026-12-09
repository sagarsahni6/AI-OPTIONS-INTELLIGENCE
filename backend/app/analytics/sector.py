from __future__ import annotations

from datetime import UTC
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerAdapter
from app.core.cache import shared_cache
from app.core.time_utils import utc_now
from app.indicators.engine import calculate_indicators
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument

SECTOR_UNIVERSE = [
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "NIFTY_IT",
    "NIFTY_AUTO",
    "NIFTY_PHARMA",
    "NIFTY_METAL",
    "NIFTY_FMCG",
    "RELIANCE",
    "TCS",
]


async def compute_sector_rotation_and_correlation(
    db: AsyncSession,
    broker: BrokerAdapter,
) -> dict[str, Any]:
    """Compute SmartAPI sector relative strength, RSI momentum, rotation quadrant, and correlation matrix."""
    adapter = getattr(broker, "adapter_name", "mock")
    cache_key = f"analytics:sector:{adapter}"
    cached = await shared_cache.get_json(cache_key)
    if isinstance(cached, dict) and "sectors" in cached:
        return cached

    mkt = MarketDataService(broker)
    await mkt.ensure_instruments_synced(db)

    instruments = (
        await db.scalars(
            select(Instrument).where(
                Instrument.underlying_name.in_(SECTOR_UNIVERSE),
                Instrument.instrument_type.in_(["INDEX", "EQ"]),
                Instrument.is_active.is_(True),
            )
        )
    ).all()
    by_underlying: dict[str, Instrument] = {}
    for inst in instruments:
        # Prefer INDEX row if both INDEX and EQ exist for a benchmark
        if inst.underlying_name not in by_underlying or inst.instrument_type == "INDEX":
            by_underlying[inst.underlying_name] = inst

    end_utc = utc_now()
    returns_map: dict[str, np.ndarray] = {}
    sector_rows: list[dict[str, Any]] = []

    quotes_map = await mkt._fetch_quotes_map(list(by_underlying.values()))
    nifty_chg = 0.0

    temp_rows: list[dict[str, Any]] = []
    for sym in SECTOR_UNIVERSE:
        sec_inst = by_underlying.get(sym)
        if sec_inst is None:
            continue
        q = quotes_map.get((sec_inst.exchange, sec_inst.token))
        if q is None:
            try:
                q = await broker.get_quote(sec_inst.exchange, sec_inst.token, sec_inst.trading_symbol)
            except Exception:
                q = None
        if q is None:
            continue
        chg_pct = float(((q.ltp - q.prev_close) / q.prev_close) * 100) if q.prev_close and q.prev_close > 0 else 0.0
        try:
            _, candles = await mkt.get_candles(db, sec_inst.trading_symbol, timeframe="15m", limit=80)
        except Exception:
            candles = []
        closes = np.array([float(c.close_price) for c in candles], dtype=float)
        if len(closes) >= 3:
            rets = np.diff(closes) / np.where(closes[:-1] > 0, closes[:-1], 1.0)
            returns_map[sym] = rets[-30:]
        ind = calculate_indicators(candles, timeframe="15m") if candles else None
        if sym == "NIFTY":
            nifty_chg = chg_pct
        temp_rows.append(
            {
                "symbol": sym,
                "trading_symbol": sec_inst.trading_symbol,
                "instrument_type": sec_inst.instrument_type,
                "ltp": str(q.ltp),
                "change_pct": round(chg_pct, 2),
                "rsi_14": float(ind.rsi_14) if ind and ind.rsi_14 is not None else 50.0,
                "supertrend": ind.supertrend_direction if ind else "UNAVAILABLE",
                "provenance": q.provenance.value,
            }
        )

    for row in temp_rows:
        rel_strength = round(float(row["change_pct"]) - nifty_chg, 2)
        rsi_val = float(row["rsi_14"])
        if rel_strength >= 0 and rsi_val >= 52:
            quadrant = "LEADING"
        elif rel_strength >= 0 and rsi_val < 52:
            quadrant = "IMPROVING"
        elif rel_strength < 0 and rsi_val >= 50:
            quadrant = "WEAKENING"
        else:
            quadrant = "LAGGING"
        sector_rows.append(
            {
                **row,
                "relative_strength_vs_nifty": rel_strength,
                "quadrant": quadrant,
            }
        )

    sector_rows.sort(key=lambda r: float(r["relative_strength_vs_nifty"]), reverse=True)

    # Pearson return correlation matrix for available sector series
    corr_symbols = [r["symbol"] for r in sector_rows if r["symbol"] in returns_map]
    matrix: dict[str, dict[str, float]] = {}
    for s1 in corr_symbols:
        matrix[s1] = {}
        r1 = returns_map[s1]
        for s2 in corr_symbols:
            if s1 == s2:
                matrix[s1][s2] = 1.0
                continue
            r2 = returns_map[s2]
            n = min(len(r1), len(r2))
            if n < 3:
                matrix[s1][s2] = 0.0
                continue
            a = r1[-n:]
            b = r2[-n:]
            if np.std(a) == 0 or np.std(b) == 0:
                matrix[s1][s2] = 0.0
            else:
                corr = float(np.corrcoef(a, b)[0, 1])
                matrix[s1][s2] = round(corr, 3) if np.isfinite(corr) else 0.0

    payload = {
        "as_of_utc": end_utc.astimezone(UTC).isoformat(),
        "benchmark": "NIFTY",
        "sectors": sector_rows,
        "correlation_symbols": corr_symbols,
        "correlation_matrix": matrix,
    }
    await shared_cache.set_json(cache_key, payload, ttl_seconds=60)
    return payload
