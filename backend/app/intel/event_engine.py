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
from app.core.time_utils import IST, utc_now
from app.models.market_intel import MarketEventEntry
from app.models.risk import RiskEvent

_MAJOR_RATE_OR_BUDGET_KW = ("RBI", "FOMC", "MPC", "FED", "BUDGET", "ELECTION")
_VOL_CRUSH_CATS = {"MACRO", "EARNINGS", "CENTRAL_BANK", "POLICY"}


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
    today_ist = now.astimezone(IST).date()
    u_key = underlying_name.strip().upper()
    blackout_days = max(0, int(settings.short_vol_event_blackout_days))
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

        if ev.block_new_trades and delta_days == 0:
            hard_block = True
            decisions.append(
                {
                    "calendar_entry_id": str(ev.id),
                    "title": ev.title,
                    "category": ev.category,
                    "event_date": ev.event_date.isoformat(),
                    "days_until_event": delta_days,
                    "decision": "EVENT_DAY_HARD_BLOCK",
                    "effect": "All non-hedge entries blocked during high-impact event day.",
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
