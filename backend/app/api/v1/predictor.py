"""Tomorrow Market Predictor endpoints (informational; never gates trades).

Market-wide forecasts, authenticated like Regime Lab. ``POST /run`` is
idempotent per (target_date, kind) and never overwrites a stored
forecast.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.database.session import get_db_session
from app.models.user import User
from app.predictor.service import (
    PredictorError,
    forecast_history,
    forecast_payload,
    latest_forecast,
    run_forecast,
)

router = APIRouter(prefix="/predictor", tags=["Tomorrow Market Predictor"])


class RunForecastRequest(BaseModel):
    kind: Literal["evening", "morning"]


@router.get("/latest")
async def get_latest_forecast(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await latest_forecast(db)


@router.get("/history")
async def get_forecast_history(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    return await forecast_history(db, limit=limit)


@router.post("/run")
async def post_run_forecast(
    body: RunForecastRequest,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    try:
        row = await run_forecast(db, kind=body.kind)
    except PredictorError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return forecast_payload(row)
