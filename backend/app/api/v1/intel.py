from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.core.exceptions import NotFoundError
from app.database.session import get_db_session
from app.intel.market_pulse import get_market_pulse
from app.intel.service import (
    backfill_participant_oi,
    get_fii_dii_sync_health,
    get_intel_context,
    import_fii_dii_csv,
    is_event_risk_active,
    reload_economic_calendar,
    sync_economic_events_calendar,
    sync_nse_expiry_calendar,
    sync_nse_fii_dii,
    upsert_fii_dii_snapshot_record,
)
from app.models.market_intel import FiiDiiSnapshot, MarketEventEntry
from app.models.user import User

router = APIRouter(prefix="/intel", tags=["Market Intelligence"])


class UpsertFiiDiiRequest(BaseModel):
    """Manual FII/DII override. All flow values are in ₹ crore (NSE convention)."""

    trade_date: date
    fii_net_cash_inr: Decimal = Field(description="FII net cash flow in ₹ crore")
    dii_net_cash_inr: Decimal = Field(description="DII net cash flow in ₹ crore")
    fii_index_fut_net_inr: Decimal = Field(default=Decimal("0.00"), description="₹ crore")
    fii_index_opt_net_inr: Decimal = Field(default=Decimal("0.00"), description="₹ crore")
    notes: str | None = Field(default=None, max_length=500)


class CreateMarketEventRequest(BaseModel):
    title: str = Field(min_length=3, max_length=160)
    category: str = Field(default="CUSTOM", max_length=32)
    event_date: date
    start_time_ist: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    end_time_ist: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    impact_level: str = Field(default="HIGH", pattern=r"^(HIGH|MEDIUM|LOW)$")
    block_new_trades: bool = True
    affected_symbols: list[str] = Field(default_factory=list)
    notes: str | None = Field(default=None, max_length=500)


class FiiDiiCsvImportRequest(BaseModel):
    csv_text: str = Field(min_length=15)


@router.get("/market-pulse")
async def get_live_market_pulse(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await get_market_pulse(db, get_broker_adapter())


@router.post("/fii-dii/import-csv")
async def import_fii_dii_from_csv(
    payload: FiiDiiCsvImportRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await import_fii_dii_csv(db, csv_text=payload.csv_text, user_id=current_user.id)


@router.post("/fii-dii/sync-nse")
async def sync_nse_fii_dii_endpoint(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    force: bool = Query(default=False),
) -> dict[str, Any]:
    """Fetch official NSE FII/DII Cash & Participant Index OI flow automatically."""
    res = await sync_nse_fii_dii(
        db,
        user_id=current_user.id,
        overwrite_manual=force,
    )
    if res.get("synced") and res.get("updated"):
        await record_audit_log(
            db,
            action="FII_DII_NSE_AUTO_SYNCED",
            resource_type="fii_dii_snapshot",
            actor_user_id=current_user.id,
            details={
                "trade_date": res.get("trade_date"),
                "net_bias": res.get("net_bias"),
                "combined_net_inr": res.get("combined_net_inr"),
            },
        )
        await db.commit()
    return res


@router.post("/fii-dii/backfill-participant-oi")
async def backfill_participant_oi_endpoint(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    sessions: int = Query(default=60, ge=1, le=250),
) -> dict[str, Any]:
    """Backfill FII participant-wise OI history from NSE archives."""
    res = await backfill_participant_oi(db, sessions=sessions)
    await record_audit_log(
        db,
        action="FII_PARTICIPANT_OI_BACKFILL",
        resource_type="fii_dii_snapshot",
        actor_user_id=current_user.id,
        details=res,
    )
    await db.commit()
    return res


@router.get("/sync-health")
async def get_intel_sync_health(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """FII/DII sync health + staleness alert state for dashboards."""
    ctx = await get_intel_context(db)
    return {
        "sync_health": ctx.get("sync_health") or get_fii_dii_sync_health(),
        "fii_status": (ctx.get("fii_dii") or {}).get("status"),
        "age_trading_days": (ctx.get("fii_dii") or {}).get("age_trading_days"),
        "positioning": (ctx.get("fii_dii") or {}).get("positioning"),
    }


@router.post("/events/sync-expiry-calendar")
async def sync_expiry_calendar_events(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await sync_nse_expiry_calendar(db, created_by_user_id=current_user.id)


@router.post("/events/sync-calendar")
async def sync_economic_calendar_events(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    reload_economic_calendar()
    return await sync_economic_events_calendar(db, created_by_user_id=current_user.id)


@router.get("/summary")
async def get_market_intel_summary(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await get_intel_context(db)


@router.get("/fii-dii")
async def list_fii_dii_snapshots(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=15, ge=1, le=60),
) -> list[dict[str, Any]]:
    rows = (await db.scalars(select(FiiDiiSnapshot).order_by(desc(FiiDiiSnapshot.trade_date)).limit(limit))).all()
    return [
        {
            "id": str(r.id),
            "trade_date": r.trade_date.isoformat(),
            "fii_net_cash_inr": str(r.fii_net_cash_inr),
            "dii_net_cash_inr": str(r.dii_net_cash_inr),
            "fii_index_fut_net_inr": str(r.fii_index_fut_net_inr),
            "fii_index_opt_net_inr": str(r.fii_index_opt_net_inr),
            "combined_net_inr": str((r.fii_net_cash_inr + r.dii_net_cash_inr).quantize(Decimal("0.01"))),
            "fii_idx_fut_long_contracts": r.fii_idx_fut_long_contracts,
            "fii_idx_fut_short_contracts": r.fii_idx_fut_short_contracts,
            "fii_idx_fut_net_contracts": r.fii_idx_fut_net_contracts,
            "fii_idx_opt_net_bullish_contracts": r.fii_idx_opt_net_bullish_contracts,
            "participant_oi_source": r.participant_oi_source,
            "net_bias": r.net_bias,
            "source": "NSE_AUTO" if str(r.notes or "").startswith("NSE Auto-Sync") else "MANUAL",
            "notes": r.notes,
        }
        for r in rows
    ]


@router.post("/fii-dii")
async def upsert_fii_dii_snapshot(
    payload: UpsertFiiDiiRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    try:
        row, _ = await upsert_fii_dii_snapshot_record(
            db,
            trade_date=payload.trade_date,
            fii_cash=payload.fii_net_cash_inr,
            dii_cash=payload.dii_net_cash_inr,
            fii_fut=payload.fii_index_fut_net_inr,
            fii_opt=payload.fii_index_opt_net_inr,
            notes=payload.notes or "Manual institutional flow override",
            user_id=current_user.id,
            overwrite_manual=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await db.flush()

    await record_audit_log(
        db,
        action="FII_DII_UPDATED",
        resource_type="fii_dii_snapshot",
        actor_user_id=current_user.id,
        details={"trade_date": payload.trade_date.isoformat(), "net_bias": row.net_bias},
    )
    await db.commit()
    return {
        "id": str(row.id),
        "trade_date": row.trade_date.isoformat(),
        "fii_net_cash_inr": str(row.fii_net_cash_inr),
        "dii_net_cash_inr": str(row.dii_net_cash_inr),
        "fii_index_fut_net_inr": str(row.fii_index_fut_net_inr),
        "fii_index_opt_net_inr": str(row.fii_index_opt_net_inr),
        "combined_net_inr": str((row.fii_net_cash_inr + row.dii_net_cash_inr).quantize(Decimal("0.01"))),
        "net_bias": row.net_bias,
        "source": "MANUAL",
        "notes": row.notes,
    }


@router.get("/events")
async def list_market_events(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    rows = (
        await db.scalars(
            select(MarketEventEntry)
            .where(MarketEventEntry.is_active.is_(True))
            .order_by(MarketEventEntry.event_date.asc(), MarketEventEntry.created_at.desc())
            .limit(50)
        )
    ).all()
    active_block, blocking = await is_event_risk_active(db)
    return {
        "event_risk_active": active_block,
        "blocking_events": blocking,
        "events": [
            {
                "id": str(r.id),
                "title": r.title,
                "category": r.category,
                "event_date": r.event_date.isoformat(),
                "start_time_ist": r.start_time_ist,
                "end_time_ist": r.end_time_ist,
                "impact_level": r.impact_level,
                "block_new_trades": r.block_new_trades,
                "affected_symbols": r.affected_symbols,
                "source": r.source,
                "notes": r.notes,
            }
            for r in rows
        ],
    }


@router.post("/events")
async def create_market_event(
    payload: CreateMarketEventRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = MarketEventEntry(
        title=payload.title.strip(),
        category=payload.category.strip().upper(),
        event_date=payload.event_date,
        start_time_ist=payload.start_time_ist,
        end_time_ist=payload.end_time_ist,
        impact_level=payload.impact_level.upper(),
        block_new_trades=payload.block_new_trades,
        affected_symbols=[s.strip().upper() for s in payload.affected_symbols if s.strip()],
        source="MANUAL",
        notes=payload.notes,
        created_by_user_id=current_user.id,
        is_active=True,
    )
    db.add(row)
    await db.flush()
    await record_audit_log(
        db,
        action="MARKET_EVENT_CREATED",
        resource_type="market_event_entry",
        actor_user_id=current_user.id,
        resource_id=str(row.id),
        details={"title": row.title, "event_date": row.event_date.isoformat(), "block": row.block_new_trades},
    )
    await db.commit()
    return {
        "id": str(row.id),
        "title": row.title,
        "category": row.category,
        "event_date": row.event_date.isoformat(),
        "impact_level": row.impact_level,
        "block_new_trades": row.block_new_trades,
    }


@router.delete("/events/{event_id}")
async def deactivate_market_event(
    event_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = await db.get(MarketEventEntry, event_id)
    if row is None or not row.is_active:
        raise NotFoundError("MarketEventEntry", str(event_id))
    row.is_active = False
    await record_audit_log(
        db,
        action="MARKET_EVENT_REMOVED",
        resource_type="market_event_entry",
        actor_user_id=current_user.id,
        resource_id=str(row.id),
    )
    await db.commit()
    return {"id": str(row.id), "is_active": False}
