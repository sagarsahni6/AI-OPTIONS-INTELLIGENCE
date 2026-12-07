from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerAdapter
from app.core.cache import shared_cache
from app.core.logging import get_logger
from app.market_data.ingestion.service import MarketDataService

logger = get_logger(__name__)

HEAVYWEIGHT_CONSTITUENTS: tuple[str, ...] = (
    "HDFCBANK",
    "ICICIBANK",
    "RELIANCE",
    "INFY",
    "TCS",
    "ITC",
    "LT",
    "SBIN",
    "AXISBANK",
)


def _classify_vix(vix_level: float | None, vix_chg_pct: float | None) -> str:
    if vix_chg_pct is not None and vix_chg_pct >= 5.0:
        return "SPIKE_ALERT"
    if vix_level is None:
        return "UNKNOWN"
    if vix_level >= 18.0:
        return "ELEVATED"
    if vix_level < 14.0:
        return "CALM"
    return "NORMAL"


async def get_market_pulse(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Compute live India VIX state & NSE heavyweight constituent Advance/Decline breadth."""
    cache_key = "intel:market_pulse:latest"
    if use_cache:
        cached = await shared_cache.get_json(cache_key)
        if isinstance(cached, dict):
            return cached

    mkt = MarketDataService(broker)
    await mkt.ensure_instruments_synced(db)

    vix_level: float | None = None
    vix_chg_pct: float | None = None
    vix_prov = "UNAVAILABLE"
    try:
        vix_q = await mkt.get_quote_for_symbol(db, "INDIA_VIX")
        ltp = float(vix_q["ltp"])
        prev = float(vix_q["prev_close"]) if vix_q.get("prev_close") else None
        vix_level = round(ltp, 2)
        if prev and prev > 0:
            vix_chg_pct = round(((ltp - prev) / prev) * 100.0, 2)
        vix_prov = str(vix_q.get("provenance") or "LIVE")
    except Exception:
        pass

    advancers = 0
    decliners = 0
    unchanged = 0
    chg_sum = 0.0
    evaluated = 0
    constituent_rows: list[dict[str, Any]] = []

    for sym in HEAVYWEIGHT_CONSTITUENTS:
        try:
            q = await mkt.get_quote_for_symbol(db, sym)
            ltp = float(q["ltp"])
            prev = float(q["prev_close"]) if q.get("prev_close") else None
            chg_pct = round(((ltp - prev) / prev) * 100.0, 2) if (prev and prev > 0) else 0.0
            evaluated += 1
            chg_sum += chg_pct
            if chg_pct > 0.10:
                advancers += 1
            elif chg_pct < -0.10:
                decliners += 1
            else:
                unchanged += 1
            constituent_rows.append(
                {
                    "symbol": sym,
                    "ltp": str(Decimal(str(q["ltp"]))),
                    "change_pct": chg_pct,
                    "provenance": q.get("provenance"),
                }
            )
        except Exception as exc:
            logger.debug("constituent_quote_skip", symbol=sym, error=str(exc))
            continue

    if evaluated > 0:
        ad_ratio = (advancers - decliners) / evaluated
        avg_move = chg_sum / evaluated
        raw_breadth = (ad_ratio * 65.0) + max(-35.0, min(35.0, avg_move * 18.0))
        breadth_score = round(max(-100.0, min(100.0, raw_breadth)), 1)
    else:
        breadth_score = 0.0

    breadth_bias = "BULLISH" if breadth_score >= 20.0 else ("BEARISH" if breadth_score <= -20.0 else "NEUTRAL")
    constituent_rows.sort(key=lambda r: float(r["change_pct"]), reverse=True)

    payload = {
        "vix_level": vix_level,
        "vix_change_pct": vix_chg_pct,
        "vix_regime": _classify_vix(vix_level, vix_chg_pct),
        "vix_provenance": vix_prov,
        "constituent_breadth_score": breadth_score,
        "constituent_bias": breadth_bias,
        "advancers": advancers,
        "decliners": decliners,
        "unchanged": unchanged,
        "evaluated_count": evaluated,
        "leaders": constituent_rows[:3],
        "laggards": list(reversed(constituent_rows[-3:])) if constituent_rows else [],
        "constituents": constituent_rows,
    }
    await shared_cache.set_json(cache_key, payload, ttl_seconds=20)
    return payload
