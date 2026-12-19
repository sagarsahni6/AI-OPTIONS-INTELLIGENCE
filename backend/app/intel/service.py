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
from app.core.text_safety import fence_untrusted_text, untrusted_text_block
from app.core.time_utils import IST, to_ist, utc_now
from app.models.market import InstrumentExpiry
from app.models.market_intel import FiiDiiSnapshot, MarketEventEntry

logger = get_logger(__name__)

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
    events = raw.get("events") if isinstance(raw, dict) else []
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
) -> dict[str, Any]:
    """Upsert scheduled RBI/FOMC/CPI/Budget/earnings calendar entries into MarketEventEntry."""
    entries = load_economic_calendar_entries(calendar_path)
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
    return {"loaded_entries": len(entries), "added": added, "updated": updated}


async def is_event_risk_active(
    db: AsyncSession,
    *,
    underlying_name: str | None = None,
    now_utc: datetime | None = None,
    buffer_minutes: int | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Return True and blocking event metadata when macro/RBI/FOMC/CPI/Budget/earnings block entries."""
    now = now_utc or utc_now()
    now_ist = to_ist(now)
    today_ist = now_ist.date()
    buf_mins = max(0, int(buffer_minutes if buffer_minutes is not None else get_settings().event_risk_buffer_minutes))
    u_key = underlying_name.strip().upper() if underlying_name else None

    events = (
        await db.scalars(
            select(MarketEventEntry).where(
                MarketEventEntry.event_date == today_ist,
                MarketEventEntry.is_active.is_(True),
                MarketEventEntry.block_new_trades.is_(True),
            )
        )
    ).all()
    blocking: list[dict[str, Any]] = []
    for ev in events:
        syms = [str(s).strip().upper() for s in (getattr(ev, "affected_symbols", None) or []) if str(s).strip()]
        if syms and (u_key is None or u_key not in syms):
            continue
        start_t = _parse_hhmm(ev.start_time_ist)
        end_t = _parse_hhmm(ev.end_time_ist)
        if start_t is not None and end_t is not None:
            win_start = datetime.combine(today_ist, start_t, tzinfo=IST) - timedelta(minutes=buf_mins)
            win_end = datetime.combine(today_ist, end_t, tzinfo=IST) + timedelta(minutes=buf_mins)
            if not (win_start <= now_ist <= win_end):
                continue
        blocking.append(
            {
                "id": str(ev.id),
                "title": ev.title,
                "category": ev.category,
                "impact_level": ev.impact_level,
                "affected_symbols": syms,
                "source": getattr(ev, "source", "MANUAL"),
                "start_time_ist": ev.start_time_ist,
                "end_time_ist": ev.end_time_ist,
            }
        )
    return len(blocking) > 0, blocking


async def get_intel_context(
    db: AsyncSession,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Summarize latest FII/DII institutional flow and active macro event risk for AI & Risk engines."""
    now_ist = to_ist(now_utc or utc_now())
    latest_fii = await db.scalar(select(FiiDiiSnapshot).order_by(desc(FiiDiiSnapshot.trade_date)).limit(1))
    event_active, blocking = await is_event_risk_active(db, now_utc=now_utc)
    if latest_fii is None:
        fii_summary: dict[str, Any] = {
            "status": "NO_DATA",
            "freshness": "EOD",
            "freshness_status": "EOD_UNAVAILABLE",
            "data_age_days": None,
            "directional_use_allowed": False,
            "net_bias": "NEUTRAL",
            "reported_net_bias": "NEUTRAL",
            "fii_net_cash_inr": "0.00",
            "dii_net_cash_inr": "0.00",
            "notes": fence_untrusted_text(None, label="FII_DII_NOTE"),
            "notes_untrusted_data": untrusted_text_block(None, label="FII_DII_NOTE"),
        }
    else:
        combined = latest_fii.fii_net_cash_inr + latest_fii.dii_net_cash_inr
        age_days = max(0, (now_ist.date() - latest_fii.trade_date).days)
        # FII/DII is EOD data: directional use is allowed only through T+1.
        directional_use_allowed = age_days <= 1
        is_stale_fii = not directional_use_allowed
        fii_summary = {
            "status": "STALE" if is_stale_fii else "AVAILABLE",
            "freshness": "EOD",
            "freshness_status": "EOD_AVAILABLE" if directional_use_allowed else "EOD_STALE",
            "age_days": age_days,
            "data_age_days": age_days,
            "directional_use_allowed": directional_use_allowed,
            "trade_date": latest_fii.trade_date.isoformat(),
            "fii_net_cash_inr": str(latest_fii.fii_net_cash_inr),
            "dii_net_cash_inr": str(latest_fii.dii_net_cash_inr),
            "fii_index_fut_net_inr": str(latest_fii.fii_index_fut_net_inr),
            "fii_index_opt_net_inr": str(latest_fii.fii_index_opt_net_inr),
            "combined_net_inr": str(combined.quantize(Decimal("0.01"))),
            "net_bias": latest_fii.net_bias if directional_use_allowed else "NEUTRAL",
            "reported_net_bias": latest_fii.net_bias,
            "notes": fence_untrusted_text(latest_fii.notes, label="FII_DII_NOTE", max_length=500),
            "notes_untrusted_data": untrusted_text_block(
                latest_fii.notes, label="FII_DII_NOTE", max_length=500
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
    notes: str | None = None,
    user_id: uuid.UUID | None = None,
    overwrite_manual: bool = True,
) -> tuple[FiiDiiSnapshot, bool]:
    """Insert or update a daily FiiDiiSnapshot; optionally preserve existing manual overrides."""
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
        net_bias=bias,
        notes=notes[:500] if notes else None,
        updated_by_user_id=user_id,
    )
    db.add(row)
    return row, True


def _parse_nse_cash_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, list) or not payload:
        return None
    fii_cash: Decimal | None = None
    dii_cash: Decimal | None = None
    parsed_date: date | None = None
    for row in payload:
        if not isinstance(row, dict):
            continue
        cat = str(row.get("category") or "").strip().upper()
        dt_str = str(row.get("date") or "").strip()
        net_raw = str(row.get("netValue") or "").replace(",", "").strip()
        if not net_raw:
            continue
        if parsed_date is None and dt_str:
            for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
                try:
                    parsed_date = datetime.strptime(dt_str, fmt).date()
                    break
                except ValueError:
                    continue
        if "FII" in cat or "FPI" in cat:
            fii_cash = Decimal(net_raw).quantize(Decimal("0.01"))
        elif "DII" in cat:
            dii_cash = Decimal(net_raw).quantize(Decimal("0.01"))

    if parsed_date is None or (fii_cash is None and dii_cash is None):
        return None
    return {
        "trade_date": parsed_date,
        "fii_net_cash_inr": fii_cash or Decimal("0.00"),
        "dii_net_cash_inr": dii_cash or Decimal("0.00"),
    }


def _parse_nse_participant_oi_csv(csv_text: str) -> dict[str, int] | None:
    lines = [ln for ln in csv_text.splitlines() if ln.strip()]
    hdr_idx = next((idx for idx, ln in enumerate(lines) if "Client Type" in ln), None)
    if hdr_idx is None:
        return None
    reader = csv.DictReader(lines[hdr_idx:])
    for raw_row in reader:
        cleaned = {str(k).strip(): str(v).strip() for k, v in raw_row.items() if k is not None}
        if cleaned.get("Client Type", "").upper() != "FII":
            continue
        try:
            fut_long = int(cleaned.get("Future Index Long") or 0)
            fut_short = int(cleaned.get("Future Index Short") or 0)
            opt_ce_long = int(cleaned.get("Option Index Call Long") or 0)
            opt_ce_short = int(cleaned.get("Option Index Call Short") or 0)
            opt_pe_long = int(cleaned.get("Option Index Put Long") or 0)
            opt_pe_short = int(cleaned.get("Option Index Put Short") or 0)
            return {
                "fii_idx_fut_long": fut_long,
                "fii_idx_fut_short": fut_short,
                "fii_idx_fut_net_contracts": fut_long - fut_short,
                "fii_idx_opt_net_bullish_contracts": (opt_ce_long - opt_ce_short) - (opt_pe_long - opt_pe_short),
            }
        except (TypeError, ValueError):
            return None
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
        return {
            "synced": False,
            "updated": False,
            "reason": "NSE FII/DII feed temporarily unavailable; manual override remains active.",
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
        notes=notes,
        user_id=user_id,
        overwrite_manual=overwrite_manual,
    )
    await db.commit()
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
        "combined_net_inr": str(combined),
        "net_bias": row.net_bias,
        "participant_oi": oi_stats,
        "notes": row.notes,
    }


async def import_fii_dii_csv(
    db: AsyncSession,
    *,
    csv_text: str,
    user_id: uuid.UUID,
) -> dict[str, Any]:
    """Import historical/daily FII & DII net flows from standardized CSV text."""
    reader = csv.DictReader(io.StringIO(csv_text))
    imported = 0
    for row in reader:
        dt_raw = (row.get("trade_date") or row.get("date") or "").strip()
        if not dt_raw:
            continue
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
        imported += 1
    await db.commit()
    return {"imported_rows": imported}
