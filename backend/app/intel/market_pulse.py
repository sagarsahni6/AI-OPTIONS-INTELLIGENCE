from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerAdapter
from app.core.cache import shared_cache
from app.core.logging import get_logger
from app.market_data.ingestion.service import MarketDataService

logger = get_logger(__name__)

# NIFTY 50 constituents (breadth universe). Breadth over the full index is
# still index-correlated, but advance/decline across 50 names carries real
# divergence information that 9 heavyweights cannot.
NIFTY50_CONSTITUENTS: tuple[str, ...] = (
    "ADANIENT",
    "ADANIPORTS",
    "APOLLOHOSP",
    "ASIANPAINT",
    "AXISBANK",
    "BAJAJ-AUTO",
    "BAJFINANCE",
    "BAJAJFINSV",
    "BEL",
    "BHARTIARTL",
    "BPCL",
    "BRITANNIA",
    "CIPLA",
    "COALINDIA",
    "DRREDDY",
    "EICHERMOT",
    "GRASIM",
    "HCLTECH",
    "HDFCBANK",
    "HDFCLIFE",
    "HEROMOTOCO",
    "HINDALCO",
    "HINDUNILVR",
    "ICICIBANK",
    "INDUSINDBK",
    "INFY",
    "ITC",
    "JSWSTEEL",
    "KOTAKBANK",
    "LT",
    "M&M",
    "MARUTI",
    "NESTLEIND",
    "NTPC",
    "ONGC",
    "POWERGRID",
    "RELIANCE",
    "SBILIFE",
    "SBIN",
    "SHRIRAMFIN",
    "SUNPHARMA",
    "TATACONSUM",
    "TATAMOTORS",
    "TATASTEEL",
    "TCS",
    "TECHM",
    "TITAN",
    "TRENT",
    "ULTRACEMCO",
    "WIPRO",
)

# Backwards-compatible alias (older imports/tests).
HEAVYWEIGHT_CONSTITUENTS: tuple[str, ...] = NIFTY50_CONSTITUENTS[:9]

_MIN_BREADTH_EVALUATED = 20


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


def _breadth_provenance(provenances: list[str]) -> str:
    """Worst-case provenance across evaluated constituents.

    LIVE only when every evaluated quote is LIVE; vetoes downstream require
    LIVE, so any mock/stale constituent downgrades the whole breadth read.
    """
    if not provenances:
        return "UNAVAILABLE"
    uniq = {p.upper() for p in provenances}
    if uniq == {"LIVE"}:
        return "LIVE"
    if "LIVE" in uniq:
        return "MIXED"
    return sorted(uniq)[0]


async def get_market_pulse(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Compute live India VIX state & NIFTY-50 Advance/Decline breadth."""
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
    provenances: list[str] = []

    quotes = await mkt.get_quotes_for_symbols(db, list(NIFTY50_CONSTITUENTS))
    for sym in NIFTY50_CONSTITUENTS:
        q = quotes.get(sym)
        if q is None:
            continue
        try:
            ltp = float(q["ltp"])
            prev = float(q["prev_close"]) if q.get("prev_close") else None
            if prev is None or prev <= 0:
                continue
            chg_pct = round(((ltp - prev) / prev) * 100.0, 2)
        except Exception as exc:
            logger.debug("constituent_quote_skip", symbol=sym, error=str(exc))
            continue
        evaluated += 1
        chg_sum += chg_pct
        if chg_pct > 0.10:
            advancers += 1
        elif chg_pct < -0.10:
            decliners += 1
        else:
            unchanged += 1
        prov = str(q.get("provenance") or "UNAVAILABLE")
        provenances.append(prov)
        constituent_rows.append(
            {
                "symbol": sym,
                "ltp": str(Decimal(str(q["ltp"]))),
                "change_pct": chg_pct,
                "provenance": prov,
            }
        )

    if evaluated >= _MIN_BREADTH_EVALUATED:
        ad_ratio = (advancers - decliners) / evaluated
        avg_move = chg_sum / evaluated
        raw_breadth = (ad_ratio * 65.0) + max(-35.0, min(35.0, avg_move * 18.0))
        breadth_score: float | None = round(max(-100.0, min(100.0, raw_breadth)), 1)
        breadth_status = "AVAILABLE"
    else:
        # Too few constituents resolved: breadth is honestly unavailable,
        # not a neutral-looking 0.0.
        breadth_score = None
        breadth_status = "UNAVAILABLE"

    breadth_bias = (
        "UNAVAILABLE"
        if breadth_score is None
        else ("BULLISH" if breadth_score >= 20.0 else ("BEARISH" if breadth_score <= -20.0 else "NEUTRAL"))
    )
    constituent_rows.sort(key=lambda r: float(r["change_pct"]), reverse=True)

    payload = {
        "vix_level": vix_level,
        "vix_change_pct": vix_chg_pct,
        "vix_regime": _classify_vix(vix_level, vix_chg_pct),
        "vix_provenance": vix_prov,
        "constituent_breadth_score": breadth_score,
        "constituent_bias": breadth_bias,
        "breadth_status": breadth_status,
        "breadth_provenance": _breadth_provenance(provenances),
        "breadth_universe": "NIFTY50",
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
