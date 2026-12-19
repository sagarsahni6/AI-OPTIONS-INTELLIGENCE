"""Phase 6 Event Engine: RBI/FOMC/CPI/Budget/earnings decisions logged against exact calendar entries."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.core.config import get_settings
from app.core.time_utils import IST, to_ist, utc_now
from app.models.market_intel import MarketEventEntry
from app.models.risk import RiskEvent

_MAJOR_RATE_OR_BUDGET_KW = ("RBI", "FOMC", "MPC", "FED", "BUDGET", "ELECTION")
_VOL_CRUSH_CATS = {"MACRO", "EARNINGS", "CENTRAL_BANK", "POLICY"}


def _parse_hhmm(raw: str | None):
    from datetime import time as _time

    if not raw or ":" not in raw:
        return None
    try:
        hh, mm = raw.strip().split(":", 1)
        return _time(int(hh), int(mm))
    except (TypeError, ValueError):
        return None


def event_hard_block_active(ev: MarketEventEntry, *, now_ist: datetime, buffer_minutes: int) -> bool:
    """Unified event-day hard-block rule (single source of truth).

    Events with an explicit IST window block only inside window ± buffer;
    events without times block the whole event day. Both the AI pipeline
    blocker and the approval layer must use this rule so shadow evidence
    matches what execution would have done.
    """
    if not ev.block_new_trades:
        return False
    if ev.event_date != now_ist.date():
        return False
    start_t = _parse_hhmm(ev.start_time_ist)
    end_t = _parse_hhmm(ev.end_time_ist)
    if start_t is not None and end_t is not None:
        win_start = datetime.combine(now_ist.date(), start_t, tzinfo=IST) - timedelta(minutes=buffer_minutes)
        win_end = datetime.combine(now_ist.date(), end_t, tzinfo=IST) + timedelta(minutes=buffer_minutes)
        return win_start <= now_ist <= win_end
    return True


def _event_applies_to(ev: MarketEventEntry, u_key: str | None) -> bool:
    affected = [str(s).strip().upper() for s in (ev.affected_symbols or []) if str(s).strip()]
    if not affected or "ALL" in affected:
        return True
    return u_key is not None and u_key in affected


async def evaluate_event_risk(
    db: AsyncSession,
    *,
    underlying_name: str | None = None,
    now_utc: datetime | None = None,
    buffer_minutes: int | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Unified event-risk evaluation used by pipeline, approvals and intel API."""
    now = now_utc or utc_now()
    now_ist = to_ist(now)
    buf_mins = max(
        0, int(buffer_minutes if buffer_minutes is not None else get_settings().event_risk_buffer_minutes)
    )
    u_key = underlying_name.strip().upper() if underlying_name else None
    events = (
        await db.scalars(
            select(MarketEventEntry).where(
                MarketEventEntry.event_date == now_ist.date(),
                MarketEventEntry.is_active.is_(True),
                MarketEventEntry.block_new_trades.is_(True),
            )
        )
    ).all()
    blocking: list[dict[str, Any]] = []
    for ev in events:
        if not _event_applies_to(ev, u_key):
            continue
        if not event_hard_block_active(ev, now_ist=now_ist, buffer_minutes=buf_mins):
            continue
        blocking.append(
            {
                "id": str(ev.id),
                "title": ev.title,
                "category": ev.category,
                "impact_level": ev.impact_level,
                "affected_symbols": [str(s).strip().upper() for s in (ev.affected_symbols or [])],
                "source": getattr(ev, "source", "MANUAL"),
                "start_time_ist": ev.start_time_ist,
                "end_time_ist": ev.end_time_ist,
                "decision": "EVENT_DAY_HARD_BLOCK",
            }
        )
    return len(blocking) > 0, blocking


async def evaluate_event_engine_decisions(
    db: AsyncSession,
    *,
    underlying_name: str,
    strategy_code: str | None = None,
    is_short_vol: bool = False,
    is_explicit_event_structure: bool = False,
    now_utc: datetime | None = None,
    user_id: uuid.UUID | None = None,
    log_decisions: bool = True,
) -> dict[str, Any]:
    """Evaluate RBI/FOMC/CPI/Budget/earnings calendar impact & log causing calendar entry IDs."""
    settings = get_settings()
    now = now_utc or utc_now()
    now_ist = now.astimezone(IST)
    today_ist = now_ist.date()
    u_key = underlying_name.strip().upper()
    blackout_days = max(0, int(settings.short_vol_event_blackout_days))
    buffer_minutes = max(0, int(settings.event_risk_buffer_minutes))
    horizon_end = today_ist + timedelta(days=max(2, blackout_days))

    entries = list(
        (
            await db.scalars(
                select(MarketEventEntry).where(
                    MarketEventEntry.is_active.is_(True),
                    MarketEventEntry.event_date >= today_ist - timedelta(days=1),
                    MarketEventEntry.event_date <= horizon_end,
                )
            )
        ).all()
    )

    relevant: list[MarketEventEntry] = []
    for ev in entries:
        affected = [str(s).strip().upper() for s in (ev.affected_symbols or [])]
        if affected and "ALL" not in affected and u_key not in affected:
            continue
        relevant.append(ev)

    hard_block = False
    short_vol_blackout = False
    halve_size = False
    iv_crush_eligible = False
    size_multiplier = Decimal("1.00")
    decisions: list[dict[str, Any]] = []

    for ev in relevant:
        delta_days = (ev.event_date - today_ist).days
        title_up = (ev.title or "").upper()
        cat_up = (ev.category or "").upper()
        impact_up = (ev.impact_level or "HIGH").upper()
        is_major_macro = any(kw in title_up for kw in _MAJOR_RATE_OR_BUDGET_KW) or cat_up in {
            "CENTRAL_BANK",
            "BUDGET",
            "MACRO",
        }
        in_2d_window = 0 <= delta_days <= blackout_days

        if event_hard_block_active(ev, now_ist=now_ist, buffer_minutes=buffer_minutes):
            hard_block = True
            decisions.append(
                {
                    "calendar_entry_id": str(ev.id),
                    "title": ev.title,
                    "category": ev.category,
                    "event_date": ev.event_date.isoformat(),
                    "days_until_event": delta_days,
                    "decision": "EVENT_DAY_HARD_BLOCK",
                    "effect": (
                        "Entries blocked inside the event window (±buffer) for "
                        f"{ev.title}; events without times block the full day."
                    ),
                }
            )
        if in_2d_window and (is_major_macro or impact_up == "HIGH"):
            if is_short_vol and not is_explicit_event_structure:
                short_vol_blackout = True
                decisions.append(
                    {
                        "calendar_entry_id": str(ev.id),
                        "title": ev.title,
                        "category": ev.category,
                        "event_date": ev.event_date.isoformat(),
                        "days_until_event": delta_days,
                        "decision": "SHORT_VOL_2D_BLACKOUT",
                        "effect": f"Short-vol blocked within {blackout_days}d of major catalyst ({ev.title}).",
                    }
                )
            else:
                halve_size = True
                size_multiplier = Decimal("0.50")
                decisions.append(
                    {
                        "calendar_entry_id": str(ev.id),
                        "title": ev.title,
                        "category": ev.category,
                        "event_date": ev.event_date.isoformat(),
                        "days_until_event": delta_days,
                        "decision": "POSITION_SIZE_HALVED_0_5X",
                        "effect": f"Position size automatically halved (0.5x) near catalyst {ev.title}.",
                    }
                )
        if delta_days in {-1, 0} and (cat_up in _VOL_CRUSH_CATS or "CPI" in title_up or "EARN" in title_up):
            iv_crush_eligible = True
            decisions.append(
                {
                    "calendar_entry_id": str(ev.id),
                    "title": ev.title,
                    "category": ev.category,
                    "event_date": ev.event_date.isoformat(),
                    "days_until_event": delta_days,
                    "decision": "IV_CRUSH_STRUCTURE_ELIGIBLE",
                    "effect": f"Post/at catalyst IV-crush structure tagged for {ev.title}.",
                }
            )

    if log_decisions and decisions:
        await record_audit_log(
            db,
            action="EVENT_ENGINE_DECISION",
            resource_type="market_event_calendar",
            actor_user_id=user_id,
            resource_id=decisions[0]["calendar_entry_id"],
            details={
                "underlying_name": u_key,
                "strategy_code": strategy_code,
                "hard_block": hard_block,
                "short_vol_blackout": short_vol_blackout,
                "size_multiplier": str(size_multiplier),
                "iv_crush_eligible": iv_crush_eligible,
                "causing_entries": decisions,
            },
        )
        if hard_block or short_vol_blackout or halve_size:
            db.add(
                RiskEvent(
                    user_id=user_id,
                    event_type="EVENT_ENGINE_ACTION",
                    severity="WARNING" if not hard_block else "CRITICAL",
                    message=(
                        f"Event engine applied {[d['decision'] for d in decisions]} for {u_key} "
                        f"from calendar entries {[d['calendar_entry_id'] for d in decisions]}"
                    ),
                    metadata_payload={"causing_entries": decisions, "strategy_code": strategy_code},
                    occurred_at=now,
                )
            )
        await db.commit()

    return {
        "underlying_name": u_key,
        "strategy_code": strategy_code,
        "hard_block": hard_block,
        "short_vol_blackout": short_vol_blackout,
        "halve_size": halve_size,
        "size_multiplier": str(size_multiplier),
        "iv_crush_eligible": iv_crush_eligible,
        "causing_entries": decisions,
    }
