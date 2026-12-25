"""Tomorrow Market Predictor service: run, read, settle, notify.

Guardrails: forecasts are informational display + Telegram only. This
service is deliberately NOT wired into the opportunity scanner and never
overrides the EV gate, risk engine, sizing, PAPER lock or CNC lock. It
places and sizes no orders.

Immutability: a forecast row is inserted once per (target_date, kind)
and never updated. Re-running the same kind for the same target returns
the stored row unchanged. Scoring writes only to ``predictor_scores``.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.market_session import is_nse_trading_day
from app.core.time_utils import IST, to_utc, utc_now
from app.models.predictor import PredictorForecast, PredictorScore
from app.models.system import NotificationDelivery
from app.models.user import User
from app.notifications.service import NotificationService, NotificationType, telegram_configured
from app.predictor.calendar import (
    next_session_date,
    session_close_ist,
    session_open_ist,
    target_date_for,
)
from app.predictor.engine import (
    CALIBRATION_THRESHOLD_SESSIONS,
    MODEL_VERSION,
    compute_forecast,
    score_forecast,
)
from app.predictor.explain import explain_forecast
from app.predictor.features import UNDERLYING, collect_features, load_session_outcome

logger = get_logger(__name__)


class PredictorError(Exception):
    """Forecast cannot be produced honestly right now (API maps to 4xx)."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


# --------------------------------------------------------------------------
# Serialisation (fixed API contract)
# --------------------------------------------------------------------------


def forecast_payload(row: PredictorForecast) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "target_date": row.target_date.isoformat(),
        "generated_at": to_utc(row.generated_at).isoformat(),
        "reference_close": float(row.reference_close),
        "direction": {k: float(row.direction.get(k) or 0.0) for k in ("up", "flat", "down")},
        "range": {
            "low": float(row.range_band.get("low") or 0.0),
            "high": float(row.range_band.get("high") or 0.0),
            "confidence": float(row.range_band.get("confidence") or 0.0),
        },
        "gap": {k: float(row.gap.get(k) or 0.0) for k in ("up", "flat", "down")},
        "regime": row.regime,
        "regime_probabilities": (
            {k: float(v) for k, v in row.regime_probabilities.items()} if row.regime_probabilities else None
        ),
        "drivers": list(row.drivers or []),
        "explanation": row.explanation,
        "explanation_source": row.explanation_source,
        "model_version": row.model_version,
        "calibrated": bool(row.calibrated),
        "features": list(row.feature_snapshot or []),
    }


def _score_payload(score: PredictorScore | None) -> dict[str, Any] | None:
    if score is None or score.status != "SCORED":
        return None
    return {
        "brier_direction": float(score.brier_direction) if score.brier_direction is not None else None,
        "range_hit": bool(score.range_hit),
        "gap_correct": bool(score.gap_correct),
        "brier_gap": float(score.brier_gap) if score.brier_gap is not None else None,
        "actual": score.actual,
    }


async def track_record(db: AsyncSession) -> dict[str, Any]:
    rows = (
        await db.execute(
            select(PredictorForecast.target_date, PredictorScore)
            .join(PredictorScore, PredictorScore.forecast_id == PredictorForecast.id)
            .where(PredictorScore.status == "SCORED")
        )
    ).all()
    scored_sessions = len({target for target, _score in rows})
    briers = [float(s.brier_direction) for _t, s in rows if s.brier_direction is not None]
    range_hits = [bool(s.range_hit) for _t, s in rows if s.range_hit is not None]
    gap_hits = [bool(s.gap_correct) for _t, s in rows if s.gap_correct is not None]
    return {
        "scored_sessions": scored_sessions,
        "brier_direction_avg": round(sum(briers) / len(briers), 6) if briers else None,
        "range_hit_rate": round(sum(range_hits) / len(range_hits), 6) if range_hits else None,
        "gap_accuracy": round(sum(gap_hits) / len(gap_hits), 6) if gap_hits else None,
        "calibrated": scored_sessions >= CALIBRATION_THRESHOLD_SESSIONS,
        "calibration_threshold": CALIBRATION_THRESHOLD_SESSIONS,
    }


async def _existing_forecast(db: AsyncSession, *, target_date: Any, kind: str) -> PredictorForecast | None:
    return await db.scalar(
        select(PredictorForecast).where(
            PredictorForecast.underlying_name == UNDERLYING,
            PredictorForecast.target_date == target_date,
            PredictorForecast.kind == kind,
        )
    )


# --------------------------------------------------------------------------
# Telegram (existing outbox; honest queueing)
# --------------------------------------------------------------------------


def _telegram_text(payload: dict[str, Any]) -> tuple[str, str]:
    d = payload["direction"]
    g = payload["gap"]
    band = payload["range"]
    kind_label = "Evening forecast" if payload["kind"] == "evening" else "Morning gap update"
    title = f"Tomorrow Market Predictor — {kind_label} for {payload['target_date']}"
    drivers = "\n".join(f"• {driver}" for driver in payload["drivers"])
    message = (
        f"Nifty vs reference close {payload['reference_close']:,.0f}: "
        f"up {d['up'] * 100:.0f}% / flat {d['flat'] * 100:.0f}% / down {d['down'] * 100:.0f}%\n"
        f"Gap: up {g['up'] * 100:.0f}% / flat {g['flat'] * 100:.0f}% / down {g['down'] * 100:.0f}%\n"
        f"Expected range {band['low']:,.0f}-{band['high']:,.0f} · Regime {payload['regime']}\n"
        f"{drivers}\n"
        "Uncalibrated rule-based forecast — informational only, not a trade signal."
    )
    return title, message


async def _notify_forecast(db: AsyncSession, row: PredictorForecast) -> dict[str, Any]:
    """Emit via the notification outbox to every active user.

    Respects existing preferences: the Telegram delivery row is queued
    in the outbox either way (honest queueing when Telegram is
    unconfigured — the dispatcher simply cannot deliver until it is
    configured, and the event records that state); the in-app event is
    always stored. Notification failure never fails the forecast.
    """
    payload = forecast_payload(row)
    title, message = _telegram_text(payload)
    configured = telegram_configured()
    user_ids = list((await db.scalars(select(User.id).where(User.is_active.is_(True)))).all())
    notifier = NotificationService()
    event_type = NotificationType.PREDICTOR_FORECAST if row.kind == "evening" else NotificationType.PREDICTOR_GAP_UPDATE
    sent = 0
    for user_id in user_ids:
        event = await notifier.emit(
            db,
            user_id=user_id,
            event_type=event_type,
            severity="INFO",
            title=title,
            message=message,
            dedup_key=f"predictor-{row.kind}-{row.target_date.isoformat()}",
            payload={
                "forecast_id": str(row.id),
                "kind": row.kind,
                "target_date": row.target_date.isoformat(),
                "direction": payload["direction"],
                "gap": payload["gap"],
                "range": payload["range"],
                "regime": payload["regime"],
                "calibrated": payload["calibrated"],
                "telegram_configured": configured,
            },
        )
        if event is None:
            continue
        sent += 1
        if not configured:
            # Queue honestly: persist the Telegram outbox row even though
            # no channel is configured yet, instead of dropping it.
            existing = await db.scalar(
                select(NotificationDelivery).where(
                    NotificationDelivery.event_id == event.id,
                    NotificationDelivery.channel == "telegram",
                )
            )
            if existing is None:
                db.add(
                    NotificationDelivery(
                        event_id=event.id,
                        channel="telegram",
                        status="PENDING",
                        attempts=0,
                        next_attempt_at=utc_now(),
                        last_error="telegram_not_configured",
                    )
                )
    if sent:
        await db.commit()
    logger.info(
        "predictor_forecast_notified",
        kind=row.kind,
        target_date=row.target_date.isoformat(),
        users=sent,
        telegram_configured=configured,
    )
    return {"notified_users": sent, "telegram_configured": configured}


# --------------------------------------------------------------------------
# Run / settle
# --------------------------------------------------------------------------


async def settle_due_forecasts(db: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    """Score every forecast whose target session has closed.

    Outcome data comes only from stored OHLC; when it is unavailable the
    forecast stays unscored with the reason recorded — never guessed.
    """
    now_utc = to_utc(now or utc_now())
    now_ist = now_utc.astimezone(IST)
    rows = (
        await db.scalars(
            select(PredictorForecast)
            .outerjoin(PredictorScore, PredictorScore.forecast_id == PredictorForecast.id)
            .where(
                (PredictorScore.id.is_(None)) | (PredictorScore.status != "SCORED"),
                PredictorForecast.target_date <= now_ist.date(),
            )
            .order_by(PredictorForecast.target_date.asc())
        )
    ).all()
    scored = 0
    unscored = 0
    for row in rows:
        if now_ist < session_close_ist(row.target_date):
            continue
        outcome = await load_session_outcome(db, target_date=row.target_date)
        score_row = await db.scalar(select(PredictorScore).where(PredictorScore.forecast_id == row.id))
        if outcome is None:
            if score_row is None:
                db.add(
                    PredictorScore(
                        forecast_id=row.id,
                        status="UNSCORED",
                        reason="outcome_ohlc_unavailable",
                    )
                )
            else:
                score_row.status = "UNSCORED"
                score_row.reason = "outcome_ohlc_unavailable"
            unscored += 1
            continue
        result = score_forecast(
            direction={k: float(row.direction.get(k) or 0.0) for k in ("up", "flat", "down")},
            gap={k: float(row.gap.get(k) or 0.0) for k in ("up", "flat", "down")},
            range_low=float(row.range_band.get("low") or 0.0),
            range_high=float(row.range_band.get("high") or 0.0),
            reference_close=float(row.reference_close),
            actual_open=outcome.open,
            actual_high=outcome.high,
            actual_low=outcome.low,
            actual_close=outcome.close,
        )
        if score_row is None:
            score_row = PredictorScore(forecast_id=row.id)
            db.add(score_row)
        score_row.status = "SCORED"
        score_row.reason = None
        score_row.scored_at = now_utc
        score_row.brier_direction = Decimal(str(result["brier_direction"]))
        score_row.range_hit = result["range_hit"]
        score_row.gap_correct = result["gap_correct"]
        score_row.brier_gap = Decimal(str(result["brier_gap"]))
        score_row.actual = result["actual"]
        scored += 1
    if scored or unscored:
        await db.commit()
    return {"scored": scored, "unscored": unscored}


async def run_forecast(
    db: AsyncSession,
    *,
    kind: str,
    now: datetime | None = None,
    nim_client: Any | None = None,
    notify: bool = True,
) -> PredictorForecast:
    """Generate (or return the stored) forecast for the target session.

    Idempotent per (target_date, kind): an existing row is returned
    unchanged and no notification is re-sent.
    """
    if kind not in {"evening", "morning"}:
        raise PredictorError(f"unknown forecast kind: {kind!r}", status_code=422)
    now_utc = to_utc(now or utc_now())
    now_ist = now_utc.astimezone(IST)
    target_date = target_date_for(kind, now_ist)

    if kind == "evening":
        # Settlement hook: score closed sessions on every evening run,
        # including idempotent re-runs, so late-arriving outcome OHLC
        # is picked up the same evening.
        await settle_due_forecasts(db, now=now_utc)

    existing = await _existing_forecast(db, target_date=target_date, kind=kind)
    if existing is not None:
        return existing

    # A forecast generated after the target session opened would have an
    # unfair track record even with as-of features; refuse it.
    if now_ist >= session_open_ist(target_date):
        raise PredictorError(
            f"{kind} forecast for {target_date.isoformat()} cannot be generated after the target session has opened",
            status_code=409,
        )

    snapshot = await collect_features(db, kind=kind, target_date=target_date, generated_at=now_utc)
    if snapshot.reference_close is None or snapshot.reference_close <= 0:
        raise PredictorError(
            "no recorded Nifty reference close before the target session; forecast not generated rather than invented",
            status_code=422,
        )

    computation = compute_forecast(
        kind=kind,
        reference_close=snapshot.reference_close,
        features=snapshot.features,
        regime_probabilities=snapshot.regime_probabilities,
        feature_completeness=snapshot.completeness,
    )
    record = await track_record(db)
    facts: dict[str, Any] = {
        "target_date": target_date.isoformat(),
        "kind": kind,
        "reference_close": round(snapshot.reference_close, 2),
        "direction_pct": {k: round(v * 100, 1) for k, v in computation.direction.items()},
        "gap_pct": {k: round(v * 100, 1) for k, v in computation.gap.items()},
        "range": {
            "low": computation.range_low,
            "high": computation.range_high,
            "confidence_pct": round(computation.range_confidence * 100, 1),
        },
        "regime": computation.regime,
        "regime_probabilities_pct": (
            {k: round(v * 100, 1) for k, v in snapshot.regime_probabilities.items()}
            if snapshot.regime_probabilities
            else None
        ),
        "drivers": computation.drivers,
        "features": snapshot.entries,
        "model_version": MODEL_VERSION,
        "calibrated": record["calibrated"],
    }
    drivers, explanation, source = await explain_forecast(
        db, facts=facts, deterministic_drivers=computation.drivers, nim_client=nim_client
    )

    row = PredictorForecast(
        underlying_name=UNDERLYING,
        kind=kind,
        target_date=target_date,
        generated_at=now_utc,
        reference_close=Decimal(str(round(snapshot.reference_close, 2))),
        direction=computation.direction,
        gap=computation.gap,
        range_band={
            "low": computation.range_low,
            "high": computation.range_high,
            "confidence": computation.range_confidence,
        },
        regime=computation.regime,
        regime_probabilities=snapshot.regime_probabilities,
        drivers=drivers,
        explanation=explanation,
        explanation_source=source,
        model_version=MODEL_VERSION,
        calibrated=bool(record["calibrated"]),
        feature_snapshot=snapshot.entries,
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        # Concurrent run won the race; the stored row is the forecast.
        await db.rollback()
        existing = await _existing_forecast(db, target_date=target_date, kind=kind)
        if existing is not None:
            return existing
        raise
    await db.refresh(row)
    logger.info(
        "predictor_forecast_created",
        kind=kind,
        target_date=target_date.isoformat(),
        regime=row.regime,
        explanation_source=source,
    )
    if notify:
        try:
            await _notify_forecast(db, row)
        except Exception as exc:  # notification must never fail a forecast
            await db.rollback()
            logger.warning("predictor_notify_failed", error=str(exc))
    return row


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------


async def latest_forecast(db: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    now_ist = to_utc(now or utc_now()).astimezone(IST)
    upcoming = (
        await db.scalars(
            select(PredictorForecast)
            .where(PredictorForecast.target_date >= now_ist.date())
            .order_by(PredictorForecast.target_date.asc(), desc(PredictorForecast.generated_at))
            .limit(1)
        )
    ).first()
    row = upcoming or await db.scalar(select(PredictorForecast).order_by(desc(PredictorForecast.generated_at)).limit(1))
    return {
        "forecast": forecast_payload(row) if row is not None else None,
        "track_record": await track_record(db),
        "next_session_date": next_session_date(now_ist).isoformat(),
        "market_open_today": is_nse_trading_day(now_ist.date()),
    }


async def forecast_history(db: AsyncSession, *, limit: int = 30) -> dict[str, Any]:
    rows = (
        await db.execute(
            select(PredictorForecast, PredictorScore)
            .outerjoin(PredictorScore, PredictorScore.forecast_id == PredictorForecast.id)
            .order_by(desc(PredictorForecast.target_date), desc(PredictorForecast.generated_at))
            .limit(max(1, min(100, int(limit))))
        )
    ).all()
    items = []
    for forecast, score in rows:
        payload = forecast_payload(forecast)
        payload["score"] = _score_payload(score)
        items.append(payload)
    return {"items": items}


async def scored_session_count(db: AsyncSession) -> int:
    value = await db.scalar(
        select(func.count(func.distinct(PredictorForecast.target_date)))
        .join(PredictorScore, PredictorScore.forecast_id == PredictorForecast.id)
        .where(PredictorScore.status == "SCORED")
    )
    return int(value or 0)
