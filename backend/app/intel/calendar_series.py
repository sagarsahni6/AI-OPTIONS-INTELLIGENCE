"""Programmatic macro-event calendar series (RBI MPC, FOMC, CPI, Budget)
plus best-effort NSE earnings-date discovery for F&O underlyings.

Generated entries carry source="GENERATED_SCHEDULE" via the sync layer and a
note telling the operator to verify against the official calendar; they are
safety blackouts, so a one-day drift fails safe (extra caution), never open.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import httpx

from app.core.logging import get_logger

logger = get_logger(__name__)

# Published RBI MPC decision days (last day of each 3-day meeting).
_RBI_MPC_DECISION_DATES: tuple[date, ...] = (
    date(2026, 2, 6),
    date(2026, 4, 8),
    date(2026, 6, 5),
    date(2026, 8, 7),
    date(2026, 10, 8),
    date(2026, 12, 4),
    date(2027, 2, 5),
    date(2027, 4, 7),
    date(2027, 6, 4),
    date(2027, 8, 6),
    date(2027, 10, 6),
    date(2027, 12, 3),
)

# Published FOMC decision days (second day of each meeting; IST spillover is
# the following morning, so the IST event date is decision day + 1).
_FOMC_DECISION_DATES: tuple[date, ...] = (
    date(2026, 1, 28),
    date(2026, 3, 18),
    date(2026, 4, 29),
    date(2026, 6, 17),
    date(2026, 7, 29),
    date(2026, 9, 16),
    date(2026, 10, 28),
    date(2026, 12, 9),
    date(2027, 1, 27),
    date(2027, 3, 17),
    date(2027, 4, 28),
    date(2027, 6, 16),
    date(2027, 7, 28),
    date(2027, 9, 15),
    date(2027, 10, 27),
    date(2027, 12, 8),
)

_GENERATED_NOTE = "Generated from the published schedule; verify against the official calendar."


def _entry(
    *,
    title: str,
    category: str,
    event_date: date,
    start_time_ist: str | None,
    end_time_ist: str | None,
    impact_level: str = "HIGH",
    block_new_trades: bool = True,
    affected_symbols: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "title": title,
        "category": category,
        "event_date": event_date.isoformat(),
        "start_time_ist": start_time_ist,
        "end_time_ist": end_time_ist,
        "impact_level": impact_level,
        "block_new_trades": block_new_trades,
        "affected_symbols": affected_symbols or [],
        "notes": _GENERATED_NOTE,
        "generated": True,
    }


def generate_macro_calendar_entries(*, from_date: date, horizon_days: int = 400) -> list[dict[str, Any]]:
    """RBI/FOMC/CPI/Budget entries for [from_date, from_date + horizon]."""
    horizon_end = date.fromordinal(from_date.toordinal() + max(30, horizon_days))
    entries: list[dict[str, Any]] = []

    for d in _RBI_MPC_DECISION_DATES:
        if from_date <= d <= horizon_end:
            entries.append(
                _entry(
                    title="RBI Monetary Policy Committee (MPC) Decision",
                    category="CENTRAL_BANK",
                    event_date=d,
                    start_time_ist="10:00",
                    end_time_ist="14:30",
                )
            )

    for d in _FOMC_DECISION_DATES:
        ist_date = date.fromordinal(d.toordinal() + 1)
        if from_date <= ist_date <= horizon_end:
            entries.append(
                _entry(
                    title="US FOMC Rate Decision (Overnight Spillover)",
                    category="CENTRAL_BANK",
                    event_date=ist_date,
                    start_time_ist="09:15",
                    end_time_ist="11:30",
                )
            )

    # India CPI is released around the 12th of each month (prior month data).
    cursor = date(from_date.year, from_date.month, 12)
    while cursor <= horizon_end:
        if cursor >= from_date:
            entries.append(
                _entry(
                    title="India CPI Inflation Release",
                    category="MACRO",
                    event_date=cursor,
                    start_time_ist="16:00",
                    end_time_ist="17:30",
                    impact_level="MEDIUM",
                    block_new_trades=False,
                )
            )
        cursor = date(cursor.year + (cursor.month // 12), (cursor.month % 12) + 1, 12)

    for year in (from_date.year, from_date.year + 1):
        budget = date(year, 2, 1)
        if from_date <= budget <= horizon_end:
            entries.append(
                _entry(
                    title=f"Union Budget {year}-{str(year + 1)[-2:]} Presentation",
                    category="BUDGET",
                    event_date=budget,
                    start_time_ist="11:00",
                    end_time_ist="15:30",
                )
            )

    entries.sort(key=lambda e: e["event_date"])
    return entries


_NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


def parse_nse_board_meeting_payload(payload: Any, *, fno_symbols: set[str]) -> list[dict[str, Any]]:
    """Parse NSE board-meeting intimations into earnings calendar entries.

    Only intimations whose purpose mentions financial results/earnings for
    F&O underlyings become entries; everything else is ignored.
    """
    entries: list[dict[str, Any]] = []
    rows = payload if isinstance(payload, list) else []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or row.get("Symbol") or "").strip().upper()
        purpose = str(row.get("purpose") or row.get("Purpose") or "").lower()
        if symbol not in fno_symbols:
            continue
        if not any(kw in purpose for kw in ("result", "earning", "financial")):
            continue
        raw_date = str(
            row.get("bm_date") or row.get("boardMeetingDate") or row.get("date") or ""
        ).strip()
        ev_date: date | None = None
        for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
            try:
                from datetime import datetime

                ev_date = datetime.strptime(raw_date[:11], fmt).date()
                break
            except ValueError:
                continue
        if ev_date is None:
            continue
        key = (symbol, ev_date.isoformat())
        if key in seen:
            continue
        seen.add(key)
        entries.append(
            _entry(
                title=f"{symbol} Quarterly Earnings Release",
                category="EARNINGS",
                event_date=ev_date,
                start_time_ist=None,
                end_time_ist=None,
                impact_level="HIGH",
                block_new_trades=True,
                affected_symbols=[symbol],
            )
        )
    return entries


async def fetch_nse_earnings_entries(
    *,
    fno_symbols: set[str],
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Best-effort NSE board-meeting earnings discovery (empty on failure)."""
    client_kwargs: dict[str, Any] = {"headers": _NSE_HEADERS, "timeout": 12.0, "follow_redirects": True}
    if transport is not None:
        client_kwargs["transport"] = transport
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(
                "https://www.nseindia.com/api/corporate-board-meetings?index=equities",
                headers={"Referer": "https://www.nseindia.com/companies-listing/corporate-filings-board-meetings"},
            )
            if resp.status_code in {401, 403}:
                await client.get("https://www.nseindia.com")
                resp = await client.get(
                    "https://www.nseindia.com/api/corporate-board-meetings?index=equities",
                    headers={
                        "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-board-meetings"
                    },
                )
            if resp.status_code != 200:
                logger.warning("nse_earnings_fetch_failed", status_code=resp.status_code)
                return []
            return parse_nse_board_meeting_payload(resp.json(), fno_symbols=fno_symbols)
    except Exception as exc:
        logger.warning("nse_earnings_fetch_error", error=str(exc))
        return []
