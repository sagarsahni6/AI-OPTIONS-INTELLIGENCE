from __future__ import annotations

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

UTC = UTC
IST = ZoneInfo("Asia/Kolkata")

NSE_MARKET_OPEN = time(9, 15, 0)
NSE_0DTE_ENTRY_CUTOFF = time(13, 30, 0)  # No new 0DTE entries after 13:30 IST (Phase 4 exit discipline)
NSE_0DTE_FLATTEN = time(15, 15, 0)  # Flatten open 0DTE positions by 15:15 IST
NSE_EXPIRY_POSITION_FLATTEN = time(15, 20, 0)  # Flatten expiring contracts by 15:20 before 15:30 cutoff
NSE_EXPIRY_CONTRACT_CUTOFF = time(15, 30, 0)  # Expiring contracts cease trading at 15:30 IST
NSE_INTRADAY_SQUAREOFF = time(15, 30, 0)  # EOD intraday flatten starts 15:30, completes by 15:35
NSE_EOD_FLATTEN_DEADLINE = time(15, 35, 0)
NSE_MARKET_CLOSE = time(15, 45, 0)  # F&O session open until 15:45 IST


def utc_now() -> datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.now(UTC)


def to_utc(dt: datetime) -> datetime:
    """Normalize naive (assumed UTC) or aware datetime into UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_ist(dt: datetime) -> datetime:
    """Convert datetime to Asia/Kolkata timezone."""
    return to_utc(dt).astimezone(IST)


def format_ist_iso(dt: datetime) -> str:
    """Format timestamp as ISO-8601 string in Asia/Kolkata."""
    return to_ist(dt).isoformat()


def is_nse_market_open(
    dt: datetime | None = None,
    holidays: set[date] | None = None,
) -> bool:
    """Determine if NSE F&O normal trading session is currently open."""
    if holidays is None:
        from app.core.market_session import get_holiday_map

        holiday_dates = set(get_holiday_map().keys())
    else:
        holiday_dates = holidays
    now_ist = to_ist(dt or utc_now())
    if now_ist.weekday() >= 5:
        return False
    if now_ist.date() in holiday_dates:
        return False
    current_t = now_ist.time()
    return NSE_MARKET_OPEN <= current_t < NSE_MARKET_CLOSE
