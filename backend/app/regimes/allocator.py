"""Adaptive Regime Classifier (TREND / RANGE / VOL_EXPANSION -> 3-sleeve allocator) with shadow proof gate."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.core.config import get_settings
from app.core.exceptions import SafetyViolationError
from app.core.time_utils import to_utc, utc_now
from app.models.trading import TradeJournal
from app.models.user import SystemSetting
from app.risk.profit_gates import SLEEVE_BUDGET_LIMITS, classify_strategy_sleeve, group_logical_journal_trades

MACRO_REGIMES = ("TREND", "RANGE", "VOL_EXPANSION")


def map_granular_to_macro_regime(granular_regime: str) -> str:
    reg = (granular_regime or "").upper()
    if reg in {"BULLISH_TREND", "BEARISH_TREND", "TREND"}:
        return "TREND"
    if reg in {"HIGH_VOLATILITY", "VOL_EXPANSION"}:
        return "VOL_EXPANSION"
    return "RANGE"


def compute_sleeve_allocation_for_macro_regime(
    granular_or_macro_regime: str,
    *,
    iv_percentile: float | None = None,
    classifier_version: str = "v1.0.0",
) -> dict[str, Any]:
    """Allocate 100% risk across Phase 4 three sleeves strictly inside [min_pct, max_pct] bounds."""
    macro = map_granular_to_macro_regime(granular_or_macro_regime)
    if macro == "RANGE":
        weights = {"CORE_PREMIUM": 60.0, "WEEKLY_THETA": 25.0, "DIRECTIONAL": 15.0}
    elif macro == "TREND":
        weights = {"CORE_PREMIUM": 50.0, "WEEKLY_THETA": 25.0, "DIRECTIONAL": 25.0}
    else:  # VOL_EXPANSION
        if iv_percentile is not None and iv_percentile >= 65.0:
            weights = {"CORE_PREMIUM": 55.0, "WEEKLY_THETA": 20.0, "DIRECTIONAL": 25.0}
        else:
            weights = {"CORE_PREMIUM": 50.0, "WEEKLY_THETA": 25.0, "DIRECTIONAL": 25.0}

    # Verify strict compliance with Phase 4 SLEEVE_BUDGET_LIMITS
    for sleeve_key, w in weights.items():
        lim = SLEEVE_BUDGET_LIMITS[sleeve_key]
        clamped = max(float(lim["min_pct"]), min(float(lim["max_pct"]), w))
        weights[sleeve_key] = round(clamped, 2)

    return {
        "classifier_version": classifier_version,
        "input_regime": granular_or_macro_regime,
        "macro_regime": macro,
        "sleeve_allocation_pct": weights,
        "total_pct": round(sum(weights.values()), 2),
    }


async def evaluate_classifier_promotion(
    db: AsyncSession,
    *,
    candidate_version: str,
    user_id: uuid.UUID | None = None,
    promote: bool = False,
    actor_user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Require >=4w (28d) & >=30 closed recorded trades shadow proof before activating a classifier change."""
    settings = get_settings()
    min_days = int(settings.classifier_shadow_min_days)
    min_trades = int(settings.classifier_shadow_min_trades)
    cand_ver = candidate_version.strip()

    stmt = select(TradeJournal).where(
        TradeJournal.outcome_status.in_(["WIN", "LOSS", "BREAKEVEN"]),
    )
    if user_id is not None:
        stmt = stmt.where(TradeJournal.user_id == user_id)
    rows = list((await db.scalars(stmt.order_by(TradeJournal.exit_ts.asc()))).all())
    logical = group_logical_journal_trades(rows)

    trades_count = len(logical)
    ts_points = [
        to_utc(t)
        for tr in logical
        for t in (tr.get("entry_ts"), tr.get("exit_ts"))
        if t is not None
    ]
    span_days = max(0, (max(ts_points) - min(ts_points)).days) if len(ts_points) >= 2 else 0

    baseline_pnl = 0.0
    candidate_pnl = 0.0
    for tr in logical:
        net = float(tr["net_pnl_inr"])
        sleeve = classify_strategy_sleeve(strategy_code=tr["strategy_code"])
        alloc = compute_sleeve_allocation_for_macro_regime(tr["market_regime"], classifier_version=cand_ver)
        tilt = alloc["sleeve_allocation_pct"].get(sleeve, 25.0) / float(SLEEVE_BUDGET_LIMITS[sleeve]["target_pct"])
        baseline_pnl += net
        candidate_pnl += net * tilt

    baseline_exp = round(baseline_pnl / trades_count, 2) if trades_count > 0 else 0.0
    candidate_exp = round(candidate_pnl / trades_count, 2) if trades_count > 0 else 0.0

    blockers: list[str] = []
    if span_days < min_days:
        blockers.append(f"CLASSIFIER_SHADOW_WINDOW_UNDER_{min_days}_DAYS")
    if trades_count < min_trades:
        blockers.append(f"CLASSIFIER_SHADOW_TRADES_UNDER_{min_trades}")
    if candidate_exp <= 0.0 or candidate_exp < baseline_exp:
        blockers.append("CLASSIFIER_NO_EXPECTANCY_IMPROVEMENT_OVER_BASELINE")

    eligible = len(blockers) == 0
    if promote:
        if not eligible:
            raise SafetyViolationError(
                f"Classifier promotion blocked pending shadow-mode proof: {', '.join(blockers)}",
                code="CLASSIFIER_SHADOW_PROOF_REQUIRED",
                details={"blockers": blockers, "trades": trades_count, "days": span_days},
            )
        now = utc_now()
        payload = {
            "active_version": cand_ver,
            "promoted_at": now.isoformat(),
            "shadow_trades": trades_count,
            "shadow_days": span_days,
            "baseline_expectancy_inr": baseline_exp,
            "candidate_expectancy_inr": candidate_exp,
        }
        row = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == "active_regime_classifier"))
        if row is None:
            db.add(
                SystemSetting(
                    setting_key="active_regime_classifier",
                    setting_value=payload,
                    description="Active shadow-proven regime classifier version",
                    updated_by=actor_user_id,
                    last_changed_at=now,
                )
            )
        else:
            row.setting_value = payload
            row.updated_by = actor_user_id
            row.last_changed_at = now
        await record_audit_log(
            db,
            action="REGIME_CLASSIFIER_PROMOTED",
            resource_type="regime_classifier",
            actor_user_id=actor_user_id,
            resource_id=cand_ver,
            details=payload,
        )
        await db.commit()

    return {
        "candidate_version": cand_ver,
        "eligible_for_promotion": eligible,
        "promoted": bool(promote and eligible),
        "shadow_days": span_days,
        "required_shadow_days": min_days,
        "shadow_trades": trades_count,
        "required_shadow_trades": min_trades,
        "baseline_expectancy_inr": baseline_exp,
        "candidate_expectancy_inr": candidate_exp,
        "blockers": blockers,
    }
