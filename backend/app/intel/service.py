from __future__ import annotations

import csv
import io
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import to_ist, utc_now
from app.models.market import InstrumentExpiry
from app.models.market_intel import FiiDiiSnapshot, MarketEventEntry


def _parse_hhmm(raw: str | None) -> time | None:
    if not raw or ":" not in raw:
        return None
    try:
        hh, mm = raw.strip().split(":", 1)
        return time(int(hh), int(mm))
    except (TypeError, ValueError):
        return None


async def is_event_risk_active(
    db: AsyncSession,
    *,
    now_utc: datetime | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Return True and active blocking event metadata when a HIGH-impact macro/news event blocks entries."""
    now = now_utc or utc_now()
    now_ist = to_ist(now)
    today_ist = now_ist.date()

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
        start_t = _parse_hhmm(ev.start_time_ist)
        end_t = _parse_hhmm(ev.end_time_ist)
        if start_t is not None and end_t is not None:
            if not (start_t <= now_ist.time() <= end_t):
                continue
        blocking.append(
            {
                "id": str(ev.id),
                "title": ev.title,
                "category": ev.category,
                "impact_level": ev.impact_level,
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
            "net_bias": "NEUTRAL",
            "fii_net_cash_inr": "0.00",
            "dii_net_cash_inr": "0.00",
        }
    else:
        combined = latest_fii.fii_net_cash_inr + latest_fii.dii_net_cash_inr
        age_days = max(0, (now_ist.date() - latest_fii.trade_date).days)
        is_stale_fii = age_days > 3
        fii_summary = {
            "status": "STALE" if is_stale_fii else "AVAILABLE",
            "age_days": age_days,
            "trade_date": latest_fii.trade_date.isoformat(),
            "fii_net_cash_inr": str(latest_fii.fii_net_cash_inr),
            "dii_net_cash_inr": str(latest_fii.dii_net_cash_inr),
            "fii_index_fut_net_inr": str(latest_fii.fii_index_fut_net_inr),
            "fii_index_opt_net_inr": str(latest_fii.fii_index_opt_net_inr),
            "combined_net_inr": str(combined.quantize(Decimal("0.01"))),
            "net_bias": "NEUTRAL" if is_stale_fii else latest_fii.net_bias,
            "notes": latest_fii.notes,
        }
    upcoming = (
        await db.scalars(
            select(MarketEventEntry)
            .where(MarketEventEntry.event_date >= now_ist.date(), MarketEventEntry.is_active.is_(True))
            .order_by(MarketEventEntry.event_date.asc())
            .limit(10)
        )
    ).all()
    return {
        "fii_dii": fii_summary,
        "event_risk_active": event_active,
        "blocking_events": blocking,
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
        # Derive next 4 Thursdays (NIFTY) safely when InstrumentExpiry hasn't been synced yet
        for offset in range(28):
            dt = today_ist + timedelta(days=offset)
            if dt.weekday() == 3:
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
        combined = fii_cash + dii_cash + fii_fut
        bias = (
            "BULLISH"
            if combined > Decimal("250.00")
            else ("BEARISH" if combined < Decimal("-250.00") else "NEUTRAL")
        )

        existing = await db.scalar(select(FiiDiiSnapshot).where(FiiDiiSnapshot.trade_date == t_date))
        if existing is None:
            db.add(
                FiiDiiSnapshot(
                    trade_date=t_date,
                    fii_net_cash_inr=fii_cash,
                    dii_net_cash_inr=dii_cash,
                    fii_index_fut_net_inr=fii_fut,
                    fii_index_opt_net_inr=fii_opt,
                    net_bias=bias,
                    notes=(row.get("notes") or "CSV import")[:500],
                    updated_by_user_id=user_id,
                )
            )
        else:
            existing.fii_net_cash_inr = fii_cash
            existing.dii_net_cash_inr = dii_cash
            existing.fii_index_fut_net_inr = fii_fut
            existing.fii_index_opt_net_inr = fii_opt
            existing.net_bias = bias
            existing.updated_by_user_id = user_id
        imported += 1
    await db.commit()
    return {"imported_rows": imported}
