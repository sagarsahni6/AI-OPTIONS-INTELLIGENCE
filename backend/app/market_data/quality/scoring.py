"""Per-symbol market data quality scoring (freshness, interval continuity/gaps, order-book integrity)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerQuote
from app.core.config import DataProvenance, get_settings
from app.core.time_utils import NSE_MARKET_CLOSE, NSE_MARKET_OPEN, to_ist, to_utc, utc_now
from app.market_data.quality.validator import validate_quote_quality
from app.models.market import Instrument, MarketCandle, MarketTick, OptionContractHistory


@dataclass(slots=True)
class SymbolDataQualityScore:
    symbol: str
    overall_score: Decimal
    freshness_score: Decimal
    continuity_score: Decimal
    book_integrity_score: Decimal
    is_fresh: bool
    is_healthy: bool
    age_ms: int
    gap_count: int
    missing_interval_ratio: float
    book_valid: bool
    spread_pct: Decimal | None
    issues: list[str]
    provenance: str
    evaluated_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for key in ("overall_score", "freshness_score", "continuity_score", "book_integrity_score"):
            d[key] = str(d[key])
        d["spread_pct"] = str(self.spread_pct) if self.spread_pct is not None else None
        return d


def _extract_candle_ts(bar: Any) -> datetime | None:
    raw = getattr(bar, "candle_ts_utc", None) or getattr(bar, "candle_ts", None) or getattr(bar, "bar_ts", None)
    if isinstance(raw, datetime):
        return to_utc(raw)
    raw_tick = getattr(bar, "tick_ts", None)
    return to_utc(raw_tick) if isinstance(raw_tick, datetime) else None


def score_quote_continuity_and_book(
    symbol: str,
    candles: Sequence[Any],
    quote: BrokerQuote,
    *,
    expected_interval_seconds: int = 300,
    max_stale_ms: int | None = None,
    max_spread_pct: Decimal = Decimal("2.50"),
    min_healthy_score: Decimal | None = None,
    now_utc: datetime | None = None,
) -> SymbolDataQualityScore:
    """Evaluate a symbol across quote freshness (40), continuity/gaps (30), and book integrity (30)."""
    settings = get_settings()
    stale_cap = max_stale_ms if max_stale_ms is not None else settings.market_data_stale_ms
    min_score = (
        min_healthy_score
        if min_healthy_score is not None
        else Decimal(str(settings.min_symbol_data_quality_score))
    )
    now = to_utc(now_utc or utc_now())
    qv = validate_quote_quality(quote, max_stale_ms=stale_cap, now_utc=now, require_depth_prices=False)
    issues: list[str] = list(qv.warnings)

    # 1. Freshness component (0..40)
    if not qv.is_fresh or qv.provenance == DataProvenance.STALE:
        freshness_pts = Decimal("0.00")
        if "STALE_QUOTE" not in issues:
            issues.append("STALE_QUOTE")
    else:
        ratio = min(1.0, max(0.0, qv.age_ms / float(max(1, stale_cap))))
        freshness_pts = Decimal(str(round(40.0 - 20.0 * ratio, 2)))

    # 2. Continuity / gap detection across intraday timestamps (0..30)
    timestamps = sorted(ts for ts in (_extract_candle_ts(b) for b in candles) if ts is not None)
    gap_count = 0
    expected_steps = max(1, len(timestamps) - 1)
    missing_intervals = 0
    threshold_s = max(30.0, float(expected_interval_seconds) * 1.5)
    for prev_ts, curr_ts in zip(timestamps, timestamps[1:], strict=False):
        prev_ist = to_ist(prev_ts)
        curr_ist = to_ist(curr_ts)
        # Only measure intra-session continuity during regular NSE session on the same trading date
        if prev_ist.date() != curr_ist.date():
            continue
        if not (NSE_MARKET_OPEN <= prev_ist.time() <= NSE_MARKET_CLOSE and curr_ist.time() <= NSE_MARKET_CLOSE):
            continue
        delta_s = (curr_ts - prev_ts).total_seconds()
        if delta_s > threshold_s:
            gap_count += 1
            missed = max(1, int(delta_s // max(1, expected_interval_seconds)) - 1)
            missing_intervals += missed

    missing_ratio = round(min(1.0, missing_intervals / float(max(1, expected_steps + missing_intervals))), 4)
    continuity_num = max(0.0, 30.0 - (missing_ratio * 60.0) - (gap_count * 4.0))
    continuity_pts = Decimal(str(round(continuity_num, 2)))
    if gap_count >= 4 or missing_ratio >= 0.40:
        issues.append("GAP_DEGRADED")

    # 3. Order-book / spread integrity (0..30)
    book_valid = True
    depth_inverted = False
    if quote.bids and len(quote.bids) > 1:
        for i in range(1, len(quote.bids)):
            if quote.bids[i].price > quote.bids[i - 1].price:
                depth_inverted = True
                break
    if not depth_inverted and quote.asks and len(quote.asks) > 1:
        for i in range(1, len(quote.asks)):
            if quote.asks[i].price < quote.asks[i - 1].price:
                depth_inverted = True
                break
    if depth_inverted:
        issues.append("DEPTH_INVERTED")

    bad_book_flags = {"NON_POSITIVE_LTP", "CROSSED_BID_ASK", "ZERO_BID_OR_ASK", "MISSING_BID_ASK", "DEPTH_INVERTED"}
    if any(flag in bad_book_flags for flag in issues):
        book_valid = False
        book_pts = Decimal("0.00")
    elif qv.spread_pct is not None and max_spread_pct > Decimal("0"):
        sp_ratio = min(2.0, float(qv.spread_pct / max_spread_pct))
        if sp_ratio > 1.0:
            issues.append("SPREAD_EXCEEDS_MAX")
        book_pts = Decimal(str(round(max(0.0, 30.0 * (1.0 - 0.5 * sp_ratio)), 2)))
    elif quote.bid_price is None or quote.ask_price is None:
        # Index spot quotes may legitimately omit bid/ask L1 when ltp is healthy
        book_pts = Decimal("20.00")
    else:
        book_pts = Decimal("25.00")

    overall = (freshness_pts + continuity_pts + book_pts).quantize(Decimal("0.01"))
    is_healthy = (
        qv.is_fresh
        and book_valid
        and overall >= min_score
        and "GAP_DEGRADED" not in issues
    )
    return SymbolDataQualityScore(
        symbol=symbol.strip().upper(),
        overall_score=overall,
        freshness_score=freshness_pts,
        continuity_score=continuity_pts,
        book_integrity_score=book_pts,
        is_fresh=qv.is_fresh,
        is_healthy=is_healthy,
        age_ms=qv.age_ms,
        gap_count=gap_count,
        missing_interval_ratio=missing_ratio,
        book_valid=book_valid,
        spread_pct=qv.spread_pct,
        issues=list(dict.fromkeys(issues)),
        provenance=qv.provenance.value,
        evaluated_at_utc=now.isoformat(),
    )


async def compute_symbol_data_quality(
    db: AsyncSession,
    *,
    instrument: Instrument | None,
    symbol: str,
    quote: BrokerQuote,
    max_stale_ms: int | None = None,
    max_spread_pct: Decimal = Decimal("2.50"),
    now_utc: datetime | None = None,
) -> SymbolDataQualityScore:
    """Compute live per-symbol quality metrics backed by stored MarketCandle/Tick continuity."""
    candles: Sequence[Any] = []
    interval_s = 300
    if instrument is not None:
        candles = (
            await db.scalars(
                select(MarketCandle)
                .where(MarketCandle.instrument_id == instrument.id, MarketCandle.timeframe == "5m")
                .order_by(desc(MarketCandle.candle_ts))
                .limit(24)
            )
        ).all()
        if not candles and instrument.instrument_type in {"OPTIDX", "OPTSTK"}:
            interval_s = 60
            candles = (
                await db.scalars(
                    select(OptionContractHistory)
                    .where(OptionContractHistory.instrument_id == instrument.id)
                    .order_by(desc(OptionContractHistory.bar_ts))
                    .limit(24)
                )
            ).all()
        if not candles:
            interval_s = 60
            candles = (
                await db.scalars(
                    select(MarketTick)
                    .where(MarketTick.instrument_id == instrument.id)
                    .order_by(desc(MarketTick.tick_ts))
                    .limit(30)
                )
            ).all()

    return score_quote_continuity_and_book(
        symbol=symbol,
        candles=candles,
        quote=quote,
        expected_interval_seconds=interval_s,
        max_stale_ms=max_stale_ms,
        max_spread_pct=max_spread_pct,
        now_utc=now_utc,
    )
