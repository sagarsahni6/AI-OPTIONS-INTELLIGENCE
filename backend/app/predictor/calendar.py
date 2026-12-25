"""Trading-day arithmetic for the predictor, reusing the platform calendar.

All holiday knowledge comes from ``app.core.market_session`` (the NSE
holiday JSON + custom holidays); nothing is hardcoded here. Example:
Thu 24 Dec 2026 evening -> Fri 25 Dec is Christmas (holiday), so the
target session is Mon 28 Dec 2026.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from app.core.market_session import is_nse_trading_day
from app.core.time_utils import IST, NSE_MARKET_CLOSE, NSE_MARKET_OPEN

_MAX_SCAN_DAYS = 31


def next_trading_day(day: date, *, inclusive: bool = False) -> date:
    """First NSE trading day after ``day`` (or on/after it if inclusive)."""
    candidate = day if inclusive else day + timedelta(days=1)
    for _ in range(_MAX_SCAN_DAYS):
        if is_nse_trading_day(candidate):
            return candidate
        candidate += timedelta(days=1)
    raise ValueError(f"no NSE trading day within {_MAX_SCAN_DAYS} days after {day}")


def prev_trading_day(day: date, *, inclusive: bool = False) -> date:
    """Last NSE trading day before ``day`` (or on/before it if inclusive)."""
    candidate = day if inclusive else day - timedelta(days=1)
    for _ in range(_MAX_SCAN_DAYS):
        if is_nse_trading_day(candidate):
            return candidate
        candidate -= timedelta(days=1)
    raise ValueError(f"no NSE trading day within {_MAX_SCAN_DAYS} days before {day}")


def last_completed_session(now_ist: datetime) -> date:
    """Most recent session whose close (15:45 IST) is already in the past."""
    today = now_ist.date()
    if is_nse_trading_day(today) and now_ist.time() >= NSE_MARKET_CLOSE:
        return today
    return prev_trading_day(today)


def target_date_for(kind: str, now_ist: datetime) -> date:
    """Target session for an evening/morning forecast generated at ``now_ist``.

    Evening: the next trading day after the last completed session.
    Morning: today when it is a trading day, else the next trading day
    (a manual morning run on a holiday still targets the next session).
    """
    if kind == "evening":
        return next_trading_day(last_completed_session(now_ist))
    if kind == "morning":
        return next_trading_day(now_ist.date(), inclusive=True)
    raise ValueError(f"unknown forecast kind: {kind!r}")


def next_session_date(now_ist: datetime) -> date:
    """The session a dashboard should point at right now.

    Today while today's session is still ahead or in progress; after the
    close (or on a holiday/weekend) the next trading day.
    """
    today = now_ist.date()
    if is_nse_trading_day(today) and now_ist.time() < NSE_MARKET_CLOSE:
        return today
    return next_trading_day(today)


def session_open_ist(day: date) -> datetime:
    return datetime.combine(day, NSE_MARKET_OPEN, tzinfo=IST)


def session_close_ist(day: date) -> datetime:
    return datetime.combine(day, NSE_MARKET_CLOSE, tzinfo=IST)


# Scheduler windows (IST). Evening runs from 16:00 until midnight so a
# late-starting process still produces the forecast before the target
# session; idempotency makes repeat ticks cheap no-ops. Morning runs in
# the pre-open window only.
EVENING_WINDOW_START = time(16, 0)
MORNING_WINDOW_START = time(8, 30)
MORNING_WINDOW_END = time(9, 10)


def scheduler_kind_due(now_ist: datetime) -> str | None:
    """Which scheduled forecast (if any) is due at ``now_ist``."""
    t = now_ist.time()
    if MORNING_WINDOW_START <= t < MORNING_WINDOW_END and is_nse_trading_day(now_ist.date()):
        return "morning"
    if t >= EVENING_WINDOW_START:
        return "evening"
    return None
