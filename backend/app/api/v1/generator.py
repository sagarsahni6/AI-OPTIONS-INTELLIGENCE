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
from app.generator.schemas import BacktestRequest, ConfirmRequest, GenerateRequest, SavedToggleRequest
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


@router.get("/preflight")
async def get_preflight(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str = Query(default="NIFTY", min_length=1, max_length=64),
) -> dict[str, Any]:
    return await generator_service.get_preflight(db, user_id=current_user.id, underlying=underlying)


@router.get("/runs")
async def list_runs(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str | None = Query(default=None, max_length=64),
    run_type: str | None = Query(default=None, max_length=16),
    limit: int = Query(default=30, ge=1, le=100),
) -> list[dict[str, Any]]:
    return await generator_service.list_runs(
        db, user_id=current_user.id, underlying=underlying, run_type=run_type, limit=limit
    )


@router.get("/candidates/compare")
async def compare_candidates(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    ids: str = Query(..., min_length=1),
) -> dict[str, Any]:
    parsed: list[uuid.UUID] = []
    for raw_id in ids.split(","):
        token = raw_id.strip()
        if not token:
            continue
        try:
            parsed.append(uuid.UUID(token))
        except ValueError as exc:
            raise SafetyViolationError(f"Invalid candidate id: {token}", code="INVALID_CANDIDATE_ID") from exc
    if not parsed:
        raise SafetyViolationError("Provide at least one candidate id", code="INVALID_CANDIDATE_ID")
    return await generator_service.compare_candidates(db, user_id=current_user.id, candidate_ids=parsed[:3])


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
    payload: SavedToggleRequest | None = None,
) -> dict[str, Any]:
    saved = True if payload is None else bool(payload.saved)
    return await generator_service.set_candidate_saved(
        db, user_id=current_user.id, candidate_id=candidate_id, saved=saved
    )


@router.delete("/candidates/{candidate_id}/save")
async def unsave_candidate(
    candidate_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await generator_service.set_candidate_saved(
        db, user_id=current_user.id, candidate_id=candidate_id, saved=False
    )


@router.post("/candidates/{candidate_id}/margin")
async def refresh_candidate_margin(
    candidate_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await generator_service.refresh_candidate_margin(
        db, user_id=current_user.id, candidate_id=candidate_id
    )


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
