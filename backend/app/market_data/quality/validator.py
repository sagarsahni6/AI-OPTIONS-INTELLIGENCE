from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.brokers.base import BrokerQuote
from app.core.config import DataProvenance
from app.core.time_utils import to_utc, utc_now


@dataclass(slots=True)
class QuoteQualityResult:
    is_valid: bool
    is_fresh: bool
    age_ms: int
    provenance: DataProvenance
    spread_points: Decimal | None
    spread_pct: Decimal | None
    warnings: list[str]


def validate_quote_quality(
    quote: BrokerQuote,
    *,
    max_stale_ms: int = 5000,
    now_utc: datetime | None = None,
    require_depth_prices: bool = False,
) -> QuoteQualityResult:
    """Validate quote freshness, price sanity, and bid-ask integrity."""
    now = to_utc(now_utc or utc_now())
    quote_ts = to_utc(quote.quote_ts_utc)
    age_ms = max(0, int((now - quote_ts).total_seconds() * 1000))
    # Epoch-sentinel timestamps mean the broker payload carried no
    # parseable exchange time: unknown age is not fresh (audit H1).
    ts_known = quote_ts.year >= 2000
    is_fresh = ts_known and age_ms <= max_stale_ms

    warnings: list[str] = []
    is_valid = True
    if not ts_known:
        warnings.append("UNKNOWN_EXCHANGE_TIMESTAMP")

    if quote.ltp <= Decimal("0"):
        is_valid = False
        warnings.append("NON_POSITIVE_LTP")

    spread_points: Decimal | None = None
    spread_pct: Decimal | None = None

    if quote.bid_price is not None and quote.ask_price is not None:
        if quote.bid_price <= Decimal("0") or quote.ask_price <= Decimal("0"):
            warnings.append("ZERO_BID_OR_ASK")
            if require_depth_prices:
                is_valid = False
        elif quote.ask_price < quote.bid_price:
            warnings.append("CROSSED_BID_ASK")
            is_valid = False
        else:
            spread_points = quote.ask_price - quote.bid_price
            mid = (quote.bid_price + quote.ask_price) / Decimal("2")
            if mid > Decimal("0"):
                spread_pct = ((spread_points / mid) * Decimal("100")).quantize(Decimal("0.0001"))
    elif require_depth_prices:
        is_valid = False
        warnings.append("MISSING_BID_ASK")

    if not is_fresh and ts_known:
        warnings.append(f"STALE_DATA_{age_ms}MS")

    provenance = DataProvenance.STALE if not is_fresh else quote.provenance
    return QuoteQualityResult(
        is_valid=is_valid and is_fresh,
        is_fresh=is_fresh,
        age_ms=age_ms,
        provenance=provenance,
        spread_points=spread_points,
        spread_pct=spread_pct,
        warnings=warnings,
    )
