from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.core.time_utils import IST, NSE_MARKET_CLOSE, NSE_MARKET_OPEN, to_ist, utc_now

NSE_PRE_OPEN_START = time(9, 0, 0)
NSE_POST_CLOSE_BUFFER_END = time(15, 50, 0)
_DEFAULT_HOLIDAY_FILE = Path(__file__).resolve().parent / "data" / "nse_holidays.json"


@lru_cache(maxsize=4)
def _load_holidays_from_file(path_str: str, mtime_ns: int) -> dict[date, str]:
    del mtime_ns
    raw = json.loads(Path(path_str).read_text(encoding="utf-8"))
    years_obj = raw.get("holidays") if isinstance(raw, dict) else {}
    parsed: dict[date, str] = {}
    if isinstance(years_obj, dict):
        for entries in years_obj.values():
            if not isinstance(entries, dict):
                continue
            for iso_str, name in entries.items():
                try:
                    parsed[date.fromisoformat(str(iso_str).strip()[:10])] = str(name)
                except ValueError:
                    continue
    return parsed


def load_nse_holidays(path: str | None = None) -> dict[date, str]:
    """Load annual NSE trading holiday calendar from JSON file (never hardcoded in Python)."""
    target = Path(path).expanduser() if path else _DEFAULT_HOLIDAY_FILE
    if not target.exists():
        return {}
    stat = target.stat()
    return dict(_load_holidays_from_file(str(target.resolve()), stat.st_mtime_ns))


def reload_holiday_calendar() -> None:
    _load_holidays_from_file.cache_clear()


def is_nse_trading_day(target_date: date | None = None, custom_holidays: str | list[str] | None = None) -> bool:
    """Return True if target_date (default today IST) is a weekday and not an NSE holiday."""
    d = target_date or to_ist(utc_now()).date()
    return d.weekday() < 5 and d not in get_holiday_map(custom_holidays)


DEFAULT_NSE_HOLIDAYS: dict[date, str] = load_nse_holidays()


@dataclass(frozen=True, slots=True)
class NSEMarketStatus:
    state: str  # OPEN, PRE_OPEN, WEEKEND, HOLIDAY, CLOSED
    is_open: bool
    is_post_close_buffer: bool
    scanner_active: bool
    monitors_active: bool
    streaming_active: bool
    workers_active: bool
    after_hours_override: bool
    reason: str
    holiday_name: str | None
    custom_holidays: list[str]
    next_open_ist: str
    next_close_ist: str | None
    seconds_until_open: int
    seconds_until_close: int | None
    paused_services: list[str]
    current_ist: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "is_open": self.is_open,
            "is_post_close_buffer": self.is_post_close_buffer,
            "scanner_active": self.scanner_active,
            "monitors_active": self.monitors_active,
            "streaming_active": self.streaming_active,
            "workers_active": self.workers_active,
            "after_hours_override": self.after_hours_override,
            "reason": self.reason,
            "holiday_name": self.holiday_name,
            "custom_holidays": self.custom_holidays,
            "next_open_ist": self.next_open_ist,
            "next_close_ist": self.next_close_ist,
            "seconds_until_open": self.seconds_until_open,
            "seconds_until_close": self.seconds_until_close,
            "paused_services": self.paused_services,
            "current_ist": self.current_ist,
        }


def parse_custom_holidays(raw: str | list[str] | None) -> list[str]:
    """Normalize custom YYYY-MM-DD holiday dates sorted uniquely."""
    if not raw:
        return []
    tokens = raw.split(",") if isinstance(raw, str) else list(raw)
    valid: set[str] = set()
    for tok in tokens:
        s = str(tok or "").strip()
        if not s:
            continue
        try:
            parsed = date.fromisoformat(s[:10])
            valid.add(parsed.isoformat())
        except ValueError:
            continue
    return sorted(valid)


def get_holiday_map(custom_holidays: str | list[str] | None = None) -> dict[date, str]:
    settings = get_settings()
    raw_custom = custom_holidays if custom_holidays is not None else settings.nse_custom_holidays
    merged = load_nse_holidays(settings.nse_holiday_calendar_path or None)
    for iso_d in parse_custom_holidays(raw_custom):
        merged.setdefault(date.fromisoformat(iso_d), "Custom NSE Holiday")
    return merged


def _find_next_open_ist(now_ist: datetime, holiday_map: dict[date, str]) -> datetime:
    candidate_date = now_ist.date()
    if now_ist.weekday() < 5 and candidate_date not in holiday_map and now_ist.time() < NSE_MARKET_OPEN:
        return datetime.combine(candidate_date, NSE_MARKET_OPEN, tzinfo=IST)
    for offset in range(1, 21):
        d = candidate_date + timedelta(days=offset)
        if d.weekday() < 5 and d not in holiday_map:
            return datetime.combine(d, NSE_MARKET_OPEN, tzinfo=IST)
    return datetime.combine(candidate_date + timedelta(days=1), NSE_MARKET_OPEN, tzinfo=IST)


def get_nse_market_status(
    now_utc: datetime | None = None,
    *,
    after_hours_override: bool | None = None,
    custom_holidays: str | list[str] | None = None,
) -> NSEMarketStatus:
    """Compute canonical NSE session state, active/paused worker flags, and countdown timers."""
    settings = get_settings()
    now_dt = now_utc or utc_now()
    now_ist = to_ist(now_dt)
    custom_list = parse_custom_holidays(
        custom_holidays if custom_holidays is not None else settings.nse_custom_holidays
    )
    holiday_map = get_holiday_map(custom_list)

    t_ist = now_ist.time()
    today_d = now_ist.date()
    holiday_name: str | None = None
    is_post_close_buffer = False

    if now_ist.weekday() >= 5:
        state = "WEEKEND"
        reason = "Weekend (NSE closed Sat/Sun)"
    elif today_d in holiday_map:
        state = "HOLIDAY"
        holiday_name = holiday_map[today_d]
        reason = f"NSE Holiday ({holiday_name})"
    elif NSE_MARKET_OPEN <= t_ist < NSE_MARKET_CLOSE:
        state = "OPEN"
        reason = "NSE Regular Trading Session (09:15-15:45 IST)"
    elif NSE_PRE_OPEN_START <= t_ist < NSE_MARKET_OPEN:
        state = "PRE_OPEN"
        reason = "NSE Pre-Open Session (09:00-09:15 IST)"
    elif NSE_MARKET_CLOSE <= t_ist <= NSE_POST_CLOSE_BUFFER_END:
        state = "CLOSED"
        is_post_close_buffer = True
        reason = "Post-close settlement buffer (15:45-15:50 IST)"
    else:
        state = "CLOSED"
        reason = (
            "Pre-market closed (opens 09:15 IST)"
            if t_ist < NSE_PRE_OPEN_START
            else "After market close (15:45 IST)"
        )

    is_open = state == "OPEN"
    req_override = (
        settings.after_hours_testing_override if after_hours_override is None else bool(after_hours_override)
    )
    # Never allow off-hours override when real live execution is enabled
    effective_override = bool(req_override and not settings.live_execution_enabled)

    scanner_active = is_open or effective_override
    monitors_active = is_open or is_post_close_buffer or effective_override
    streaming_active = is_open or (state == "PRE_OPEN") or is_post_close_buffer or effective_override
    workers_active = scanner_active

    paused_services: list[str] = []
    if not scanner_active:
        paused_services.extend(["opportunity_scanner", "auto_trader", "celery_scanner"])
    if not monitors_active:
        paused_services.extend(["position_monitors", "history_recorder", "celery_monitors"])
    if not streaming_active:
        paused_services.extend(["smartwebsocket_v2", "quotes_stream", "celery_analytics"])

    next_open_dt = _find_next_open_ist(now_ist, holiday_map)
    seconds_until_open = 0 if is_open else max(0, int((next_open_dt - now_ist).total_seconds()))

    next_close_dt: datetime | None = None
    seconds_until_close: int | None = None
    if is_open:
        next_close_dt = datetime.combine(today_d, NSE_MARKET_CLOSE, tzinfo=IST)
        seconds_until_close = max(0, int((next_close_dt - now_ist).total_seconds()))

    return NSEMarketStatus(
        state=state,
        is_open=is_open,
        is_post_close_buffer=is_post_close_buffer,
        scanner_active=scanner_active,
        monitors_active=monitors_active,
        streaming_active=streaming_active,
        workers_active=workers_active,
        after_hours_override=effective_override,
        reason=reason,
        holiday_name=holiday_name,
        custom_holidays=custom_list,
        next_open_ist=next_open_dt.isoformat(),
        next_close_ist=next_close_dt.isoformat() if next_close_dt is not None else None,
        seconds_until_open=seconds_until_open,
        seconds_until_close=seconds_until_close,
        paused_services=paused_services,
        current_ist=now_ist.isoformat(),
    )
