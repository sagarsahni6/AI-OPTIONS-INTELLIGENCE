from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.core.config import Settings, TradingMode, get_settings
from app.core.time_utils import utc_now
from app.models.system import ComplianceAttestation

REQUIRED_COMPLIANCE_CHECKS: tuple[tuple[str, str], ...] = (
    (
        "STATIC_IP_WHITELISTED",
        "Whitelisted Static IPv4 configured in Angel One SmartAPI app (NSE/INSP/77559 Nov 20, 2026 compliance).",
    ),
    (
        "SELF_CODED_RETAIL_ATTESTED",
        "Account executes self-developed code only; no misclassification of third-party vendor strategies.",
    ),
    (
        "ORDER_TAGGING_AND_OPS_CAP",
        "Order tagging enabled and API order rate capped below 10 orders/second exchange threshold.",
    ),
    (
        "ANGEL_ONE_API_PERMISSIONS",
        "Angel One SmartAPI live order permissions and TOTP session flow verified.",
    ),
    (
        "SAFETY_TESTS_VERIFIED",
        "All automated risk, duplicate-order, kill-switch, and reconciliation safety tests passed.",
    ),
)


async def ensure_compliance_rows(db: AsyncSession, user_id: uuid.UUID) -> list[ComplianceAttestation]:
    existing = {
        r.check_code: r
        for r in (await db.scalars(select(ComplianceAttestation).where(ComplianceAttestation.user_id == user_id))).all()
    }
    for code, desc in REQUIRED_COMPLIANCE_CHECKS:
        if code not in existing:
            row = ComplianceAttestation(
                user_id=user_id,
                check_code=code,
                description=desc,
                is_satisfied=False,
            )
            db.add(row)
            existing[code] = row
    await db.flush()
    return [existing[code] for code, _ in REQUIRED_COMPLIANCE_CHECKS]


async def evaluate_live_compliance_gate(
    db: AsyncSession,
    user_id: uuid.UUID,
    settings: Settings | None = None,
) -> tuple[bool, list[str], list[ComplianceAttestation]]:
    cfg = settings or get_settings()
    rows = await ensure_compliance_rows(db, user_id)
    blockers: list[str] = []

    if not cfg.live_execution_enabled:
        blockers.append("LIVE_EXECUTION_ENABLED is false")
    if cfg.trading_mode != TradingMode.LIVE_APPROVAL_REQUIRED:
        blockers.append(f"TRADING_MODE is {cfg.trading_mode.value} (must be LIVE_APPROVAL_REQUIRED)")
    if cfg.broker_adapter != "angel_one":
        blockers.append("BROKER_ADAPTER must be 'angel_one' for live execution")
    if not cfg.angel_static_ip:
        blockers.append("ANGEL_STATIC_IP is not configured")

    for r in rows:
        if not r.is_satisfied:
            blockers.append(f"Unverified compliance check: {r.check_code}")

    return len(blockers) == 0, blockers, rows


async def attest_compliance_check(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    check_code: str,
    is_satisfied: bool,
    evidence_note: str,
) -> ComplianceAttestation:
    rows = await ensure_compliance_rows(db, user_id)
    target = next((r for r in rows if r.check_code == check_code), None)
    if target is None:
        raise ValueError(f"Unknown compliance check code: {check_code}")
    target.is_satisfied = is_satisfied
    target.evidence_note = evidence_note
    target.verified_at = utc_now() if is_satisfied else None

    await record_audit_log(
        db,
        action="COMPLIANCE_CHECK_UPDATED",
        resource_type="compliance_attestation",
        actor_user_id=user_id,
        resource_id=str(target.id),
        details={"check_code": check_code, "is_satisfied": is_satisfied, "note": evidence_note},
    )
    await db.commit()
    return target
