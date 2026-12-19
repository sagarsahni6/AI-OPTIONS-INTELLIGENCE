from __future__ import annotations

import ipaddress
import uuid
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.core.config import Settings, TradingMode, get_settings
from app.core.exceptions import SafetyViolationError
from app.core.time_utils import to_utc, utc_now
from app.models.system import ComplianceAttestation
from app.models.user import EncryptedBrokerCredential

# M-14: attestations expire and must be re-verified.
ATTESTATION_MAX_AGE_DAYS = 30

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
    else:
        # M-14: the configured static IP must be a valid IPv4 address.
        try:
            ipaddress.IPv4Address(cfg.angel_static_ip.strip())
        except ValueError:
            blockers.append("ANGEL_STATIC_IP is not a valid IPv4 address")

    # M-29: bind credential/static-IP checks to this user's vault row.
    # Env-configured credentials remain acceptable for single-operator
    # setups, but when a vault row exists its registered IP must match
    # the primed runtime value (another user's primed IP must not pass).
    vault_row = await db.scalar(
        select(EncryptedBrokerCredential).where(
            EncryptedBrokerCredential.user_id == user_id,
            EncryptedBrokerCredential.broker_name == "angel_one",
            EncryptedBrokerCredential.is_active.is_(True),
        )
    )
    if vault_row is not None:
        if not vault_row.static_ip_registered:
            blockers.append("User vault credential has no registered static IP")
        elif cfg.angel_static_ip and vault_row.static_ip_registered.strip() != cfg.angel_static_ip.strip():
            blockers.append("Registered static IP does not match the primed runtime static IP")
    elif not (cfg.angel_api_key and cfg.angel_client_id):
        blockers.append("No Angel One credentials configured (user vault or environment)")

    now = utc_now()
    for r in rows:
        if not r.is_satisfied:
            blockers.append(f"Unverified compliance check: {r.check_code}")
        elif r.verified_at is None or to_utc(r.verified_at) < now - timedelta(days=ATTESTATION_MAX_AGE_DAYS):
            # M-14: stale attestations no longer satisfy the gate.
            blockers.append(f"Compliance attestation expired (re-verify): {r.check_code}")

    return len(blockers) == 0, blockers, rows


async def _fetch_egress_ipv4() -> str | None:
    """Best-effort public egress IPv4 lookup (M-14 static-IP evidence)."""
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            res = await client.get("https://api.ipify.org", params={"format": "json"})
            res.raise_for_status()
            ip = str(res.json().get("ip") or "").strip()
            ipaddress.IPv4Address(ip)
            return ip
    except Exception:
        return None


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
    if check_code == "STATIC_IP_WHITELISTED" and is_satisfied:
        # M-14: verify the registered IP against actual egress when the
        # echo lookup succeeds; an unreachable echo is recorded, not fatal.
        cfg = get_settings()
        vault_row = await db.scalar(
            select(EncryptedBrokerCredential).where(
                EncryptedBrokerCredential.user_id == user_id,
                EncryptedBrokerCredential.broker_name == "angel_one",
                EncryptedBrokerCredential.is_active.is_(True),
            )
        )
        registered_ip = (vault_row.static_ip_registered if vault_row else None) or cfg.angel_static_ip
        if not registered_ip:
            raise SafetyViolationError(
                "No static IP registered; store broker credentials with a static IP first",
                code="STATIC_IP_NOT_REGISTERED",
            )
        try:
            registered_addr = ipaddress.IPv4Address(registered_ip.strip())
        except ValueError as exc:
            raise SafetyViolationError(
                "Registered static IP is not a valid IPv4 address", code="STATIC_IP_INVALID"
            ) from exc
        egress_ip = await _fetch_egress_ipv4()
        # Egress comparison only binds for globally-routable registered
        # IPs (a real Angel-registered static IP); documentation/private
        # placeholders cannot be egress-verified.
        if egress_ip is not None and registered_addr.is_global and egress_ip != registered_ip.strip():
            raise SafetyViolationError(
                f"Static IP egress mismatch: registered {registered_ip} but egress is {egress_ip}",
                code="STATIC_IP_EGRESS_MISMATCH",
            )
        evidence_note = (
            f"{evidence_note} [egress_ip={egress_ip or 'unverified'} registered_ip={registered_ip.strip()}]"
        )[:500]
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


async def invalidate_compliance_checks(
    db: AsyncSession, *, user_id: uuid.UUID, check_codes: tuple[str, ...]
) -> None:
    """M-14: credential/IP changes force re-attestation of affected checks."""
    rows = await ensure_compliance_rows(db, user_id)
    for row in rows:
        if row.check_code in check_codes and row.is_satisfied:
            row.is_satisfied = False
            row.verified_at = None
            row.evidence_note = "Invalidated by broker credential/static-IP change; re-verify required"
    await db.flush()
