from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.market_session import is_nse_trading_day
from app.core.text_safety import fence_untrusted_text, untrusted_text_block
from app.core.time_utils import to_ist, utc_now
from app.models.market import InstrumentExpiry
from app.models.market_intel import FiiDiiSnapshot, MarketEventEntry

logger = get_logger(__name__)

# NSE reports FII/DII netValue in ₹ crore. Daily nets beyond this magnitude
# are treated as unit errors (rupees/lakh entered by mistake), not flows.
MAX_PLAUSIBLE_FLOW_CR = Decimal("100000")
# Directional use of EOD flows is allowed through the next trading session.
MAX_DIRECTIONAL_AGE_TRADING_DAYS = 1
# Sync-health alert threshold: data older than this many trading days, or
# this many consecutive sync failures, marks the feed unhealthy.
STALE_ALERT_TRADING_DAYS = 2
SYNC_FAILURE_ALERT_THRESHOLD = 3

_sync_health: dict[str, Any] = {
    "last_sync_attempt_at": None,
    "last_sync_success_at": None,
    "consecutive_sync_failures": 0,
    "last_sync_error": None,
}


def get_fii_dii_sync_health() -> dict[str, Any]:
    """Process-local FII/DII sync health (attempts, successes, failure streak)."""
    return dict(_sync_health)


def _record_sync_attempt(*, success: bool, error: str | None = None) -> None:
    now_iso = utc_now().isoformat()
    _sync_health["last_sync_attempt_at"] = now_iso
    if success:
        _sync_health["last_sync_success_at"] = now_iso
        _sync_health["consecutive_sync_failures"] = 0
        _sync_health["last_sync_error"] = None
    else:
        _sync_health["consecutive_sync_failures"] = int(_sync_health["consecutive_sync_failures"]) + 1
        _sync_health["last_sync_error"] = (error or "sync failed")[:200]


def trading_days_between(start: date, end: date) -> int:
    """NSE trading days in (start, end]; 0 when end <= start."""
    if end <= start:
        return 0
    days = 0
    cursor = start + timedelta(days=1)
    while cursor <= end:
        if is_nse_trading_day(cursor):
            days += 1
        cursor += timedelta(days=1)
    return days


def validate_flow_crore(value: Decimal, *, field: str) -> Decimal:
    """Reject implausible FII/DII magnitudes (unit-error guard, ₹ crore)."""
    if abs(value) > MAX_PLAUSIBLE_FLOW_CR:
        raise ValueError(
            f"{field}={value} exceeds plausible daily flow magnitude "
            f"(₹{MAX_PLAUSIBLE_FLOW_CR} crore); values must be in ₹ crore"
        )
    return value

_DEFAULT_ECONOMIC_CALENDAR_PATH = (
    Path(__file__).resolve().parent.parent / "core" / "data" / "economic_events.json"
)

_NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


def _parse_hhmm(raw: str | None) -> time | None:
    if not raw or ":" not in raw:
        return None
    try:
        hh, mm = raw.strip().split(":", 1)
        return time(int(hh), int(mm))
    except (TypeError, ValueError):
        return None


@lru_cache(maxsize=4)
def _load_economic_events_cached(path_str: str, mtime_ns: int) -> list[dict[str, Any]]:
    del mtime_ns
    raw = json.loads(Path(path_str).read_text(encoding="utf-8"))
    events_raw = raw.get("events") if isinstance(raw, dict) else []
    events = events_raw if isinstance(events_raw, list) else []
    return [dict(item) for item in events if isinstance(item, dict)]


def load_economic_calendar_entries(path: str | None = None) -> list[dict[str, Any]]:
    """Load scheduled RBI/FOMC/CPI/Budget/earnings event definitions from JSON file."""
    target_raw = path if path is not None else get_settings().economic_calendar_path
    target = Path(target_raw).expanduser() if target_raw else _DEFAULT_ECONOMIC_CALENDAR_PATH
    if not target.exists():
        return []
    stat = target.stat()
    return list(_load_economic_events_cached(str(target.resolve()), stat.st_mtime_ns))


def reload_economic_calendar() -> None:
    _load_economic_events_cached.cache_clear()


async def sync_economic_events_calendar(
    db: AsyncSession,
    *,
    calendar_path: str | None = None,
    created_by_user_id: uuid.UUID | None = None,
    include_generated: bool = True,
    include_earnings: bool = True,
    earnings_transport: Any | None = None,
) -> dict[str, Any]:
    """Upsert scheduled RBI/FOMC/CPI/Budget/earnings calendar entries into MarketEventEntry.

    Sources, in priority order: the operator-maintained JSON calendar, the
    generated macro series (RBI/FOMC/CPI/Budget), and best-effort NSE
    board-meeting earnings discovery for F&O underlyings.
    """
    entries = load_economic_calendar_entries(calendar_path)
    generated_count = 0
    earnings_count = 0
    if include_generated:
        from app.intel.calendar_series import generate_macro_calendar_entries

        known = {(str(e.get("title") or ""), str(e.get("event_date") or "")[:10]) for e in entries}
        for gen in generate_macro_calendar_entries(from_date=to_ist(utc_now()).date()):
            if (gen["title"], gen["event_date"]) not in known:
                entries.append(gen)
                generated_count += 1
    if include_earnings:
        from app.intel.calendar_series import fetch_nse_earnings_entries

        fno_symbols = {
            str(r).strip().upper()
            for r in (
                await db.scalars(
                    select(InstrumentExpiry.underlying_name).where(
                        InstrumentExpiry.instrument_type.in_(["OPTSTK"]),
                        InstrumentExpiry.is_active.is_(True),
                    )
                )
            ).all()
            if str(r).strip()
        }
        if fno_symbols:
            known = {(str(e.get("title") or ""), str(e.get("event_date") or "")[:10]) for e in entries}
            for earn in await fetch_nse_earnings_entries(
                fno_symbols=fno_symbols, transport=earnings_transport
            ):
                if (earn["title"], earn["event_date"]) not in known:
                    entries.append(earn)
                    earnings_count += 1
    existing_rows = (
        await db.scalars(select(MarketEventEntry).where(MarketEventEntry.source == "CALENDAR"))
    ).all()
    existing_by_key = {(e.title, e.event_date): e for e in existing_rows}

    added = 0
    updated = 0
    for item in entries:
        try:
            ev_dt = date.fromisoformat(str(item["event_date"])[:10])
        except (KeyError, ValueError):
            continue
        title = str(item.get("title") or "").strip()[:160]
        if not title:
            continue
        affected = [str(s).strip().upper() for s in (item.get("affected_symbols") or []) if str(s).strip()]
        cat = str(item.get("category") or "CUSTOM").strip().upper()[:32]
        start_t = str(item["start_time_ist"])[:8] if item.get("start_time_ist") else None
        end_t = str(item["end_time_ist"])[:8] if item.get("end_time_ist") else None
        impact = str(item.get("impact_level") or "HIGH").strip().upper()[:16]
        block = bool(item.get("block_new_trades", True))
        notes = str(item.get("notes") or "") or None

        existing = existing_by_key.get((title, ev_dt))
        if existing is None:
            db.add(
                MarketEventEntry(
                    title=title,
                    category=cat,
                    event_date=ev_dt,
                    start_time_ist=start_t,
                    end_time_ist=end_t,
                    impact_level=impact,
                    block_new_trades=block,
                    affected_symbols=affected,
                    source="CALENDAR",
                    notes=notes,
                    is_active=True,
                    created_by_user_id=created_by_user_id,
                )
            )
            added += 1
        else:
            existing.category = cat
            existing.start_time_ist = start_t
            existing.end_time_ist = end_t
            existing.impact_level = impact
            existing.block_new_trades = block
            existing.affected_symbols = affected
            existing.notes = notes
            existing.is_active = True
            updated += 1

    await db.commit()
    return {
        "loaded_entries": len(entries),
        "added": added,
        "updated": updated,
        "generated_entries": generated_count,
        "earnings_entries": earnings_count,
    }


async def is_event_risk_active(
    db: AsyncSession,
    *,
    underlying_name: str | None = None,
    now_utc: datetime | None = None,
    buffer_minutes: int | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Return True and blocking event metadata when macro/RBI/FOMC/CPI/Budget/earnings block entries.

    Delegates to the unified evaluator in ``event_engine`` so the pipeline
    blocker, approval layer and this API always agree on the same rule.
    """
    from app.intel.event_engine import evaluate_event_risk

    return await evaluate_event_risk(
        db,
        underlying_name=underlying_name,
        now_utc=now_utc,
        buffer_minutes=buffer_minutes,
    )


def _positioning_bucket(net_contracts: int | None, day_change: int | None) -> str:
    if net_contracts is None or day_change is None:
        return "UNAVAILABLE"
    if net_contracts > 0:
        return "LONG_BUILDUP" if day_change > 0 else ("LONG_UNWINDING" if day_change < 0 else "LONG_FLAT")
    if net_contracts < 0:
        return "SHORT_COVERING" if day_change > 0 else ("SHORT_BUILDUP" if day_change < 0 else "SHORT_FLAT")
    return "FLAT"


def compute_fii_positioning(rows: list[FiiDiiSnapshot]) -> dict[str, Any]:
    """FII index-futures positioning feature from persisted participant OI.

    ``rows`` must be ordered newest-first. Returns honest UNAVAILABLE states
    when participant OI was never recorded — never zero-filled positioning.
    """
    recorded = [r for r in rows if r.fii_idx_fut_net_contracts is not None]
    if not recorded:
        return {
            "status": "UNAVAILABLE",
            "reason": "participant OI not recorded yet",
            "sample_count": 0,
            "bucket": "UNAVAILABLE",
        }
    latest = recorded[0]
    net = int(latest.fii_idx_fut_net_contracts or 0)
    day_change = net - int(recorded[1].fii_idx_fut_net_contracts or 0) if len(recorded) > 1 else None
    cum_5d = net - int(recorded[5].fii_idx_fut_net_contracts or 0) if len(recorded) > 5 else None
    history = [int(r.fii_idx_fut_net_contracts or 0) for r in recorded[:60]]
    zscore: float | None = None
    if len(history) >= 10:
        mean = sum(history) / len(history)
        var = sum((h - mean) ** 2 for h in history) / len(history)
        sd = var**0.5
        zscore = round((net - mean) / sd, 3) if sd > 0 else None
    return {
        "status": "AVAILABLE",
        "trade_date": latest.trade_date.isoformat(),
        "net_contracts": net,
        "long_contracts": latest.fii_idx_fut_long_contracts,
        "short_contracts": latest.fii_idx_fut_short_contracts,
        "day_change_contracts": day_change,
        "cum_5d_change_contracts": cum_5d,
        "opt_net_bullish_contracts": latest.fii_idx_opt_net_bullish_contracts,
        "net_zscore_60": zscore,
        "sample_count": len(recorded),
        "bucket": _positioning_bucket(net, day_change),
        "source": latest.participant_oi_source,
    }


def compute_flow_score(rows: list[FiiDiiSnapshot]) -> dict[str, Any]:
    """Continuous 5-session cumulative cash-flow score in [-1, 1].

    Replaces the binary ±₹250cr bias vote: score = clamp(cum5 / 2500cr).
    ``rows`` newest-first. UNAVAILABLE when no flow history exists.
    """
    if not rows:
        return {"status": "UNAVAILABLE", "flow_score": None, "cum_5d_net_cr": None, "sessions": 0}
    window = rows[:5]
    cum = sum((r.fii_net_cash_inr + r.dii_net_cash_inr for r in window), Decimal("0"))
    score = max(Decimal("-1"), min(Decimal("1"), cum / Decimal("2500")))
    return {
        "status": "AVAILABLE",
        "flow_score": float(score.quantize(Decimal("0.0001"))),
        "cum_5d_net_cr": str(cum.quantize(Decimal("0.01"))),
        "sessions": len(window),
    }


async def get_intel_context(
    db: AsyncSession,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Summarize latest FII/DII institutional flow and active macro event risk for AI & Risk engines."""
    now_ist = to_ist(now_utc or utc_now())
    history_rows = list(
        (
            await db.scalars(
                select(FiiDiiSnapshot).order_by(desc(FiiDiiSnapshot.trade_date)).limit(65)
            )
        ).all()
    )
    latest_fii = history_rows[0] if history_rows else None
    positioning = compute_fii_positioning(history_rows)
    flow = compute_flow_score(history_rows)
    sync_health = get_fii_dii_sync_health()
    event_active, blocking = await is_event_risk_active(db, now_utc=now_utc)
    if latest_fii is None:
        fii_summary: dict[str, Any] = {
            "status": "NO_DATA",
            "freshness": "EOD",
            "freshness_status": "EOD_UNAVAILABLE",
            "data_age_days": None,
            "age_trading_days": None,
            "directional_use_allowed": False,
            "net_bias": "NEUTRAL",
            "reported_net_bias": "NEUTRAL",
            "fii_net_cash_inr": "0.00",
            "dii_net_cash_inr": "0.00",
            "notes": fence_untrusted_text(None, label="FII_DII_NOTE"),
            "notes_untrusted_data": untrusted_text_block(None, label="FII_DII_NOTE"),
        }
        stale_alert = True
    else:
        combined = latest_fii.fii_net_cash_inr + latest_fii.dii_net_cash_inr
        age_calendar_days = max(0, (now_ist.date() - latest_fii.trade_date).days)
        age_trading_days = trading_days_between(latest_fii.trade_date, now_ist.date())
        # FII/DII is EOD data: directional use through the next trading
        # session (Friday's data is fresh on Monday, age 1 trading day).
        directional_use_allowed = age_trading_days <= MAX_DIRECTIONAL_AGE_TRADING_DAYS
        is_stale_fii = not directional_use_allowed
        stale_alert = age_trading_days > STALE_ALERT_TRADING_DAYS
        fii_summary = {
            "status": "STALE" if is_stale_fii else "AVAILABLE",
            "freshness": "EOD",
            "freshness_status": "EOD_AVAILABLE" if directional_use_allowed else "EOD_STALE",
            "age_days": age_calendar_days,
            "data_age_days": age_calendar_days,
            "age_trading_days": age_trading_days,
            "directional_use_allowed": directional_use_allowed,
            "trade_date": latest_fii.trade_date.isoformat(),
            "fii_net_cash_inr": str(latest_fii.fii_net_cash_inr),
            "dii_net_cash_inr": str(latest_fii.dii_net_cash_inr),
            "fii_net_cash_cr": str(latest_fii.fii_net_cash_inr),
            "dii_net_cash_cr": str(latest_fii.dii_net_cash_inr),
            "fii_index_fut_net_inr": str(latest_fii.fii_index_fut_net_inr),
            "fii_index_opt_net_inr": str(latest_fii.fii_index_opt_net_inr),
            "combined_net_inr": str(combined.quantize(Decimal("0.01"))),
            "combined_net_cr": str(combined.quantize(Decimal("0.01"))),
            "net_bias": latest_fii.net_bias if directional_use_allowed else "NEUTRAL",
            "reported_net_bias": latest_fii.net_bias,
            "flow_score": flow.get("flow_score") if directional_use_allowed else None,
            "cum_5d_net_cr": flow.get("cum_5d_net_cr"),
            "flow_sessions": flow.get("sessions"),
            "positioning": positioning if directional_use_allowed else {**positioning, "status": "STALE"},
            "notes": fence_untrusted_text(latest_fii.notes, label="FII_DII_NOTE", max_length=500),
            "notes_untrusted_data": untrusted_text_block(
                latest_fii.notes, label="FII_DII_NOTE", max_length=500
            ),
        }
    sync_health = {
        **sync_health,
        "stale_alert": bool(
            stale_alert
            or int(sync_health.get("consecutive_sync_failures") or 0) >= SYNC_FAILURE_ALERT_THRESHOLD
        ),
    }
    upcoming = (
        await db.scalars(
            select(MarketEventEntry)
            .where(MarketEventEntry.event_date >= now_ist.date(), MarketEventEntry.is_active.is_(True))
            .order_by(MarketEventEntry.event_date.asc())
            .limit(10)
        )
    ).all()
    fenced_blocking = [
        {
            **event,
            "title": fence_untrusted_text(str(event.get("title") or ""), label="EVENT_TITLE", max_length=160),
            "title_untrusted_data": untrusted_text_block(
                str(event.get("title") or ""), label="EVENT_TITLE", max_length=160
            ),
        }
        for event in blocking
    ]
    return {
        "as_of_utc": (now_utc or utc_now()).isoformat(),
        "fii_dii": fii_summary,
        "sync_health": sync_health,
        "event_risk_active": event_active,
        "blocking_events": fenced_blocking,
        "upcoming_events_count": len(upcoming),
    }


async def sync_nse_expiry_calendar(
    db: AsyncSession,
    *,
    created_by_user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Auto-populate non-blocking weekly/monthly NSE expiry markers from InstrumentExpiry or schedule."""
    today_ist = to_ist(utc_now()).date()
    horizon_end = today_ist + timedelta(days=28)
    exp_rows = (
        await db.scalars(
            select(InstrumentExpiry).where(
                InstrumentExpiry.underlying_name.in_(["NIFTY", "BANKNIFTY", "FINNIFTY"]),
                InstrumentExpiry.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                InstrumentExpiry.is_active.is_(True),
                InstrumentExpiry.expiry_date >= today_ist,
                InstrumentExpiry.expiry_date <= horizon_end,
            )
        )
    ).all()

    targets: list[tuple[str, date]] = sorted({(r.underlying_name, r.expiry_date) for r in exp_rows})
    if not targets:
        # Derive next 4 NSE Tuesdays (NIFTY weekly) only when scrip-master InstrumentExpiry hasn't been synced yet
        for offset in range(28):
            dt = today_ist + timedelta(days=offset)
            if dt.weekday() == 1:
                targets.append(("NIFTY", dt))

    existing_rows = (
        await db.scalars(
            select(MarketEventEntry).where(
                MarketEventEntry.event_date >= today_ist,
                MarketEventEntry.category == "EXPIRY",
                MarketEventEntry.is_active.is_(True),
            )
        )
    ).all()
    existing_keys = {(e.title, e.event_date) for e in existing_rows}

    added = 0
    for u_name, exp_dt in targets[:12]:
        title = f"{u_name} Weekly/Monthly F&O Expiry"
        if (title, exp_dt) in existing_keys:
            continue
        db.add(
            MarketEventEntry(
                title=title,
                category="EXPIRY",
                event_date=exp_dt,
                start_time_ist="14:45",
                end_time_ist="15:30",
                impact_level="MEDIUM",
                block_new_trades=False,
                notes="Auto-synced NSE F&O expiry awareness window (0-DTE theta/gamma day).",
                is_active=True,
                created_by_user_id=created_by_user_id,
            )
        )
        added += 1

    await db.commit()
    return {"synced_expiries_added": added, "checked_targets": len(targets[:12])}


def compute_fii_dii_bias(
    fii_cash: Decimal,
    dii_cash: Decimal,
    fii_fut: Decimal = Decimal("0.00"),
) -> str:
    combined = fii_cash + dii_cash + fii_fut
    if combined > Decimal("250.00"):
        return "BULLISH"
    if combined < Decimal("-250.00"):
        return "BEARISH"
    return "NEUTRAL"


async def upsert_fii_dii_snapshot_record(
    db: AsyncSession,
    *,
    trade_date: date,
    fii_cash: Decimal,
    dii_cash: Decimal,
    fii_fut: Decimal = Decimal("0.00"),
    fii_opt: Decimal = Decimal("0.00"),
    participant_oi: dict[str, int] | None = None,
    participant_oi_source: str | None = None,
    notes: str | None = None,
    user_id: uuid.UUID | None = None,
    overwrite_manual: bool = True,
) -> tuple[FiiDiiSnapshot, bool]:
    """Insert or update a daily FiiDiiSnapshot; optionally preserve existing manual overrides.

    Flow values are ₹ crore (NSE convention) and magnitude-validated.
    Participant OI, when supplied, is persisted in contracts; when absent,
    previously recorded OI for the date is preserved (never zero-filled).
    """
    validate_flow_crore(fii_cash, field="fii_net_cash_inr")
    validate_flow_crore(dii_cash, field="dii_net_cash_inr")
    validate_flow_crore(fii_fut, field="fii_index_fut_net_inr")
    validate_flow_crore(fii_opt, field="fii_index_opt_net_inr")
    if trade_date > to_ist(utc_now()).date():
        raise ValueError(f"trade_date {trade_date} is in the future")
    bias = compute_fii_dii_bias(fii_cash, dii_cash, fii_fut)
    existing = await db.scalar(select(FiiDiiSnapshot).where(FiiDiiSnapshot.trade_date == trade_date))
    if existing is not None:
        existing_notes = str(existing.notes or "")
        is_manual = bool(existing.updated_by_user_id is not None and not existing_notes.startswith("NSE Auto-Sync"))
        if is_manual and not overwrite_manual:
            return existing, False
        existing.fii_net_cash_inr = fii_cash
        existing.dii_net_cash_inr = dii_cash
        existing.fii_index_fut_net_inr = fii_fut
        existing.fii_index_opt_net_inr = fii_opt
        existing.net_bias = bias
        if participant_oi is not None:
            existing.fii_idx_fut_long_contracts = participant_oi.get("fii_idx_fut_long")
            existing.fii_idx_fut_short_contracts = participant_oi.get("fii_idx_fut_short")
            existing.fii_idx_fut_net_contracts = participant_oi.get("fii_idx_fut_net_contracts")
            existing.fii_idx_opt_net_bullish_contracts = participant_oi.get(
                "fii_idx_opt_net_bullish_contracts"
            )
            existing.participant_oi_source = participant_oi_source or "NSE_PARTICIPANT_OI"
        if notes is not None:
            existing.notes = notes[:500]
        if user_id is not None:
            existing.updated_by_user_id = user_id
        return existing, True

    row = FiiDiiSnapshot(
        trade_date=trade_date,
        fii_net_cash_inr=fii_cash,
        dii_net_cash_inr=dii_cash,
        fii_index_fut_net_inr=fii_fut,
        fii_index_opt_net_inr=fii_opt,
        fii_idx_fut_long_contracts=(participant_oi or {}).get("fii_idx_fut_long"),
        fii_idx_fut_short_contracts=(participant_oi or {}).get("fii_idx_fut_short"),
        fii_idx_fut_net_contracts=(participant_oi or {}).get("fii_idx_fut_net_contracts"),
        fii_idx_opt_net_bullish_contracts=(participant_oi or {}).get("fii_idx_opt_net_bullish_contracts"),
        participant_oi_source=(participant_oi_source or "NSE_PARTICIPANT_OI") if participant_oi else None,
        net_bias=bias,
        notes=notes[:500] if notes else None,
        updated_by_user_id=user_id,
    )
    db.add(row)
    return row, True


def _parse_nse_cash_payload(payload: Any, *, today_ist: date | None = None) -> dict[str, Any] | None:
    """Parse NSE FII/DII cash payload; both categories must share one date.

    A missing category is unavailable data, not a flat 0.00 flow: zero-
    filling fabricated a neutral FII/DII bias from a one-sided payload
    (audit M5). Rows without a parseable date cannot be paired safely.
    """
    if not isinstance(payload, list) or not payload:
        return None
    today = today_ist or to_ist(utc_now()).date()
    by_date: dict[date, dict[str, Decimal]] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        cat = str(row.get("category") or "").strip().upper()
        dt_str = str(row.get("date") or "").strip()
        net_raw = str(row.get("netValue") or "").replace(",", "").strip()
        if not net_raw or not dt_str:
            continue
        row_date: date | None = None
        for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
            try:
                row_date = datetime.strptime(dt_str, fmt).date()
                break
            except ValueError:
                continue
        if row_date is None:
            continue
        if row_date > today:
            logger.warning("nse_fii_dii_future_date_rejected", trade_date=row_date.isoformat())
            continue
        try:
            value = Decimal(net_raw).quantize(Decimal("0.01"))
            validate_flow_crore(value, field="netValue")
        except Exception:
            logger.warning("nse_fii_dii_implausible_value_skipped", category=cat)
            continue
        side = "fii" if ("FII" in cat or "FPI" in cat) else ("dii" if "DII" in cat else None)
        if side is None:
            continue
        by_date.setdefault(row_date, {}).setdefault(side, value)

    complete = [d for d, sides in by_date.items() if "fii" in sides and "dii" in sides]
    if not complete:
        return None
    parsed_date = max(complete)
    return {
        "trade_date": parsed_date,
        "fii_net_cash_inr": by_date[parsed_date]["fii"],
        "dii_net_cash_inr": by_date[parsed_date]["dii"],
    }


_PARTICIPANT_OI_COLUMNS = (
    "Future Index Long",
    "Future Index Short",
    "Option Index Call Long",
    "Option Index Call Short",
    "Option Index Put Long",
    "Option Index Put Short",
)


def _parse_nse_participant_oi_csv(csv_text: str) -> dict[str, int] | None:
    """Parse FII participant OI; missing columns/values are a parse failure.

    Zero-filling a missing option column fabricated a flat positioning
    read (audit M5); comma-grouped numbers are stripped before int().
    """
    lines = [ln for ln in csv_text.splitlines() if ln.strip()]
    hdr_idx = next((idx for idx, ln in enumerate(lines) if "Client Type" in ln), None)
    if hdr_idx is None:
        return None
    reader = csv.DictReader(lines[hdr_idx:])
    fieldnames = {str(f).strip() for f in (reader.fieldnames or []) if f is not None}
    if not set(_PARTICIPANT_OI_COLUMNS).issubset(fieldnames):
        return None
    for raw_row in reader:
        cleaned = {str(k).strip(): str(v).strip() for k, v in raw_row.items() if k is not None}
        if cleaned.get("Client Type", "").upper() != "FII":
            continue
        try:
            values = {}
            for col in _PARTICIPANT_OI_COLUMNS:
                raw_val = cleaned.get(col)
                if raw_val is None or raw_val == "":
                    return None
                values[col] = int(raw_val.replace(",", ""))
        except (TypeError, ValueError):
            return None
        fut_long = values["Future Index Long"]
        fut_short = values["Future Index Short"]
        return {
            "fii_idx_fut_long": fut_long,
            "fii_idx_fut_short": fut_short,
            "fii_idx_fut_net_contracts": fut_long - fut_short,
            "fii_idx_opt_net_bullish_contracts": (
                (values["Option Index Call Long"] - values["Option Index Call Short"])
                - (values["Option Index Put Long"] - values["Option Index Put Short"])
            ),
        }
    return None


async def fetch_nse_fii_dii_live(
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any] | None:
    """Fetch official EOD FII/DII Cash flows and Participant Index OI from NSE India."""
    client_kwargs: dict[str, Any] = {
        "headers": _NSE_HEADERS,
        "timeout": 12.0,
        "follow_redirects": True,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    async with httpx.AsyncClient(**client_kwargs) as client:
        cash_resp = await client.get(
            "https://www.nseindia.com/api/fiidiiTradeReact",
            headers={"Referer": "https://www.nseindia.com/reports/fii-dii"},
        )
        if cash_resp.status_code in {401, 403}:
            await client.get("https://www.nseindia.com")
            cash_resp = await client.get(
                "https://www.nseindia.com/api/fiidiiTradeReact",
                headers={"Referer": "https://www.nseindia.com/reports/fii-dii"},
            )
        if cash_resp.status_code != 200:
            logger.warning("nse_fii_dii_fetch_failed", status_code=cash_resp.status_code)
            return None
        parsed_cash = _parse_nse_cash_payload(cash_resp.json())
        if parsed_cash is None:
            return None

        t_date: date = parsed_cash["trade_date"]
        ddmmyyyy = t_date.strftime("%d%m%Y")
        oi_stats: dict[str, int] | None = None
        try:
            oi_resp = await client.get(
                f"https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{ddmmyyyy}.csv"
            )
            if oi_resp.status_code == 200 and "Client Type" in oi_resp.text:
                oi_stats = _parse_nse_participant_oi_csv(oi_resp.text)
        except Exception as exc:
            logger.debug("nse_participant_oi_optional_skip", error=str(exc))

        return {**parsed_cash, "participant_oi": oi_stats}


async def fetch_participant_oi_for_date(
    target_date: date,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, int] | None:
    """Fetch one day's NSE participant-wise OI archive CSV (best-effort)."""
    client_kwargs: dict[str, Any] = {"headers": _NSE_HEADERS, "timeout": 12.0, "follow_redirects": True}
    if transport is not None:
        client_kwargs["transport"] = transport
    ddmmyyyy = target_date.strftime("%d%m%Y")
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(
                f"https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{ddmmyyyy}.csv"
            )
            if resp.status_code == 200 and "Client Type" in resp.text:
                return _parse_nse_participant_oi_csv(resp.text)
    except Exception as exc:
        logger.debug("nse_participant_oi_fetch_skip", trade_date=target_date.isoformat(), error=str(exc))
    return None


async def backfill_participant_oi(
    db: AsyncSession,
    *,
    sessions: int = 60,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Backfill participant OI for recent trading days missing it.

    Creates snapshot rows only when the cash-flow row already exists for the
    date (cash flows are never fabricated); OI-only dates without a cash row
    are reported as skipped so the operator can CSV-import flows first.
    """
    today = to_ist(utc_now()).date()
    targets: list[date] = []
    cursor = today
    while len(targets) < max(1, sessions) and (today - cursor).days <= sessions * 2 + 30:
        if is_nse_trading_day(cursor):
            targets.append(cursor)
        cursor -= timedelta(days=1)
    existing = {
        r.trade_date: r
        for r in (
            await db.scalars(select(FiiDiiSnapshot).where(FiiDiiSnapshot.trade_date.in_(targets)))
        ).all()
    }
    filled = 0
    skipped_no_cash_row = 0
    unavailable = 0
    for target in targets:
        row = existing.get(target)
        if row is not None and row.fii_idx_fut_net_contracts is not None:
            continue
        oi_stats = await fetch_participant_oi_for_date(target, transport=transport)
        if oi_stats is None:
            unavailable += 1
            continue
        if row is None:
            skipped_no_cash_row += 1
            continue
        row.fii_idx_fut_long_contracts = oi_stats.get("fii_idx_fut_long")
        row.fii_idx_fut_short_contracts = oi_stats.get("fii_idx_fut_short")
        row.fii_idx_fut_net_contracts = oi_stats.get("fii_idx_fut_net_contracts")
        row.fii_idx_opt_net_bullish_contracts = oi_stats.get("fii_idx_opt_net_bullish_contracts")
        row.participant_oi_source = "NSE_PARTICIPANT_OI_BACKFILL"
        filled += 1
    await db.commit()
    return {
        "sessions_checked": len(targets),
        "filled": filled,
        "skipped_no_cash_row": skipped_no_cash_row,
        "unavailable": unavailable,
    }


async def sync_nse_fii_dii(
    db: AsyncSession,
    *,
    user_id: uuid.UUID | None = None,
    overwrite_manual: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Fetch latest official NSE FII/DII data and upsert into FiiDiiSnapshot."""
    fetched = await fetch_nse_fii_dii_live(transport=transport)
    if fetched is None:
        _record_sync_attempt(success=False, error="NSE FII/DII feed unavailable")
        return {
            "synced": False,
            "updated": False,
            "reason": "NSE FII/DII feed temporarily unavailable; manual override remains active.",
            "sync_health": get_fii_dii_sync_health(),
        }

    t_date: date = fetched["trade_date"]
    fii_cash: Decimal = fetched["fii_net_cash_inr"]
    dii_cash: Decimal = fetched["dii_net_cash_inr"]
    oi_stats: dict[str, int] | None = fetched.get("participant_oi")
    oi_suffix = (
        f" · FII IdxFut OI Net {oi_stats['fii_idx_fut_net_contracts']:+,d} cts"
        if oi_stats is not None
        else ""
    )
    notes = (
        f"NSE Auto-Sync ({t_date.isoformat()}) · FII Cash ₹{fii_cash} Cr · DII Cash ₹{dii_cash} Cr{oi_suffix}"
    )

    row, updated = await upsert_fii_dii_snapshot_record(
        db,
        trade_date=t_date,
        fii_cash=fii_cash,
        dii_cash=dii_cash,
        participant_oi=oi_stats,
        participant_oi_source="NSE_PARTICIPANT_OI" if oi_stats is not None else None,
        notes=notes,
        user_id=user_id,
        overwrite_manual=overwrite_manual,
    )
    await db.commit()
    _record_sync_attempt(success=True)
    combined = (row.fii_net_cash_inr + row.dii_net_cash_inr).quantize(Decimal("0.01"))
    return {
        "synced": True,
        "updated": updated,
        "skipped_manual_override": not updated,
        "source": "NSE_AUTO",
        "id": str(row.id),
        "trade_date": row.trade_date.isoformat(),
        "fii_net_cash_inr": str(row.fii_net_cash_inr),
        "dii_net_cash_inr": str(row.dii_net_cash_inr),
        "fii_index_fut_net_inr": str(row.fii_index_fut_net_inr),
        "fii_index_opt_net_inr": str(row.fii_index_opt_net_inr),
        "fii_idx_fut_net_contracts": row.fii_idx_fut_net_contracts,
        "combined_net_inr": str(combined),
        "net_bias": row.net_bias,
        "participant_oi": oi_stats,
        "participant_oi_persisted": row.fii_idx_fut_net_contracts is not None,
        "notes": row.notes,
        "sync_health": get_fii_dii_sync_health(),
    }


async def import_fii_dii_csv(
    db: AsyncSession,
    *,
    csv_text: str,
    user_id: uuid.UUID,
) -> dict[str, Any]:
    """Import historical/daily FII & DII net flows from standardized CSV text.

    Values are ₹ crore. Malformed rows are skipped and reported instead of
    aborting the whole import.
    """
    reader = csv.DictReader(io.StringIO(csv_text))
    imported = 0
    errors: list[dict[str, Any]] = []
    for line_no, row in enumerate(reader, start=2):
        dt_raw = (row.get("trade_date") or row.get("date") or "").strip()
        if not dt_raw:
            continue
        try:
            t_date = date.fromisoformat(dt_raw)
            fii_cash = Decimal(str(row.get("fii_net_cash_inr") or row.get("fii_net") or "0"))
            dii_cash = Decimal(str(row.get("dii_net_cash_inr") or row.get("dii_net") or "0"))
            fii_fut = Decimal(str(row.get("fii_index_fut_net_inr") or "0"))
            fii_opt = Decimal(str(row.get("fii_index_opt_net_inr") or "0"))
            await upsert_fii_dii_snapshot_record(
                db,
                trade_date=t_date,
                fii_cash=fii_cash,
                dii_cash=dii_cash,
                fii_fut=fii_fut,
                fii_opt=fii_opt,
                notes=(row.get("notes") or "CSV import")[:500],
                user_id=user_id,
                overwrite_manual=True,
            )
        except Exception as exc:
            errors.append({"line": line_no, "trade_date": dt_raw, "error": str(exc)[:200]})
            continue
        imported += 1
    await db.commit()
    return {"imported_rows": imported, "skipped_rows": len(errors), "errors": errors[:20]}
