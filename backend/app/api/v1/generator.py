"""Advanced POP Strategy Generator API.

Generation and paper/shadow actions are research workflows: nothing here
places orders. ``send-to-paper`` creates a standard TradeProposal through
the approval service; ``shadow-watch`` queues shadow validation only.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles
from app.core.config import UserRole
from app.core.exceptions import SafetyViolationError
from app.database.session import get_db_session
from app.generator import service as generator_service
from app.generator.backtest import run_generator_backtest
from app.generator.schemas import BacktestRequest, ConfirmRequest, GenerateRequest
from app.models.user import User

router = APIRouter(prefix="/generator", tags=["POP Generator"])


def _require_confirmed(payload: ConfirmRequest, action: str) -> None:
    if not payload.confirmed:
        raise SafetyViolationError(f"{action} requires confirmed=true", code="CONFIRMATION_REQUIRED")


@router.get("/presets")
async def get_presets(
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    return generator_service.list_presets()


@router.post("/generate")
async def generate(
    payload: GenerateRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await generator_service.run_generation(db, user_id=current_user.id, request=payload)


@router.get("/runs/{run_id}")
async def get_run(
    run_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await generator_service.get_run_payload(db, user_id=current_user.id, run_id=run_id)


@router.get("/candidates/{candidate_id}")
async def get_candidate(
    candidate_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await generator_service.get_candidate_payload(db, user_id=current_user.id, candidate_id=candidate_id)


@router.post("/candidates/{candidate_id}/send-to-paper")
async def send_to_paper(
    candidate_id: uuid.UUID,
    payload: ConfirmRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    _require_confirmed(payload, "Sending a generator candidate to paper trading")
    return await generator_service.send_to_paper(db, user_id=current_user.id, candidate_id=candidate_id)


@router.post("/candidates/{candidate_id}/save")
async def save_candidate(
    candidate_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await generator_service.save_candidate(db, user_id=current_user.id, candidate_id=candidate_id)


@router.post("/candidates/{candidate_id}/shadow-watch")
async def shadow_watch(
    candidate_id: uuid.UUID,
    payload: ConfirmRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    _require_confirmed(payload, "Sending a generator candidate to shadow watch")
    return await generator_service.shadow_watch(db, user_id=current_user.id, candidate_id=candidate_id)


@router.post("/candidates/{candidate_id}/explain")
async def explain_candidate(
    candidate_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await generator_service.explain_candidate(db, user_id=current_user.id, candidate_id=candidate_id)


@router.get("/saved")
async def list_saved(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    return await generator_service.list_saved(db, user_id=current_user.id, limit=limit)


@router.post("/backtest")
async def backtest(
    payload: BacktestRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await run_generator_backtest(db, user_id=current_user.id, request=payload)


@router.get("/calibration")
async def get_calibration(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await generator_service.calibration_status(db)


@router.post("/calibration/train")
async def train_calibration(
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await generator_service.train_calibration(db)
