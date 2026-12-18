"""Phase 4 reporting API: weekly performance/cost/adherence, monthly equity resize & F&O tax exports."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.reporting import (
    compute_or_apply_monthly_equity_resize,
    format_fno_tax_export_csv,
    generate_indian_fno_tax_export,
    generate_journal_analytics_with_hours,
    generate_weekly_performance_report,
)
from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.core.exceptions import SafetyViolationError
from app.database.session import get_db_session
from app.models.user import User

router = APIRouter(prefix="/reports", tags=["Reporting & Tax"])


class MonthlyResizeRequest(BaseModel):
    lookback_days: int = 30
    confirmed: bool = False


@router.get("/weekly")
async def get_weekly_report(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    days: int = Query(default=7, ge=1, le=90),
) -> dict[str, Any]:
    return await generate_weekly_performance_report(db, user_id=current_user.id, days=days)


@router.get("/monthly-resize/preview")
async def preview_monthly_equity_resize(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    lookback_days: int = Query(default=30, ge=7, le=365),
) -> dict[str, Any]:
    return await compute_or_apply_monthly_equity_resize(
        db,
        user_id=current_user.id,
        broker=get_broker_adapter(),
        apply_resize=False,
        lookback_days=lookback_days,
    )


@router.post("/monthly-resize")
async def apply_monthly_equity_resize(
    payload: MonthlyResizeRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    if not payload.confirmed:
        raise SafetyViolationError(
            "Monthly realized-equity resize requires confirmed=true",
            code="CONFIRMATION_REQUIRED",
        )
    return await compute_or_apply_monthly_equity_resize(
        db,
        user_id=current_user.id,
        broker=get_broker_adapter(),
        apply_resize=True,
        lookback_days=payload.lookback_days,
    )


@router.get("/journal-analytics")
async def get_journal_analytics_breakdown(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    days: int = Query(default=90, ge=7, le=365),
    execution_mode: str | None = Query(default=None),
) -> dict[str, Any]:
    return await generate_journal_analytics_with_hours(
        db,
        user_id=current_user.id,
        days=days,
        execution_mode=execution_mode,
    )


@router.get("/tax-export")
async def export_fno_tax_report(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    financial_year: str = Query(default="2026-27"),
    execution_mode: str | None = Query(default=None),
    reconcile_broker: bool = Query(default=True),
    format: Literal["json", "csv"] = Query(default="json"),
) -> Any:
    report = await generate_indian_fno_tax_export(
        db,
        user_id=current_user.id,
        financial_year=financial_year,
        execution_mode=execution_mode,
        reconcile_broker=reconcile_broker,
    )
    if format == "csv":
        csv_body = format_fno_tax_export_csv(report)
        return Response(
            content=csv_body,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="fno_tax_export_fy_{report["financial_year"]}.csv"'
            },
        )
    return report
