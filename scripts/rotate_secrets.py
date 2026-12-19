from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.audit.service import record_audit_log  # noqa: E402
from app.core.security import CryptoVault  # noqa: E402
from app.database.session import get_session_factory  # noqa: E402
from app.models.user import EncryptedBrokerCredential, User  # noqa: E402


def _next_key_version(current: str) -> str:
    stripped = current.strip().lower()
    if stripped.startswith("v") and stripped[1:].isdigit():
        return f"v{int(stripped[1:]) + 1}"
    return "v2"


async def rotate_master_key(*, old_key: str, new_key: str, dry_run: bool = False) -> dict[str, int]:
    if len(new_key) < 32:
        raise ValueError("New ENCRYPTION_MASTER_KEY must be at least 32 characters.")
    if old_key == new_key:
        raise ValueError("Old and new ENCRYPTION_MASTER_KEY values must differ.")

    old_vault = CryptoVault(old_key)
    new_vault = CryptoVault(new_key)
    session_factory = get_session_factory()
    broker_rotated = 0
    mfa_rotated = 0

    async with session_factory() as db:
        creds = (await db.scalars(select(EncryptedBrokerCredential))).all()
        for cred in creds:
            aad = f"{cred.user_id}:{cred.broker_name}"
            plaintext = old_vault.decrypt_dict(cred.encrypted_payload, aad=aad)
            if not dry_run:
                cred.encrypted_payload = new_vault.encrypt_dict(plaintext, aad=aad)
                cred.key_version = _next_key_version(cred.key_version)
            broker_rotated += 1

        users = (await db.scalars(select(User).where(User.mfa_secret_encrypted.is_not(None)))).all()
        for user in users:
            if not user.mfa_secret_encrypted:
                continue
            aad = str(user.id)
            secret_data = old_vault.decrypt_dict(user.mfa_secret_encrypted, aad=aad)
            if not dry_run:
                user.mfa_secret_encrypted = new_vault.encrypt_dict(secret_data, aad=aad)
            mfa_rotated += 1

        if not dry_run:
            await record_audit_log(
                db,
                action="ENCRYPTION_MASTER_KEY_ROTATED",
                resource_type="crypto_vault",
                details={"broker_credentials_rotated": broker_rotated, "mfa_secrets_rotated": mfa_rotated},
            )
            await db.commit()
        else:
            await db.rollback()

    return {"broker_credentials_rotated": broker_rotated, "mfa_secrets_rotated": mfa_rotated}


def _resolve_key(cli_value: str | None, env_name: str, prompt: str) -> str:
    if cli_value:
        print(
            f"WARNING: --{env_name.lower().replace('_', '-')} passed on the command line is visible "
            "in ps output and shell history; prefer the env var or the interactive prompt.",
            file=sys.stderr,
        )
        return cli_value
    env_value = os.environ.get(env_name, "").strip()
    if env_value:
        return env_value
    return getpass.getpass(prompt)


def main() -> int:
    parser = argparse.ArgumentParser(description="Rotate ENCRYPTION_MASTER_KEY for stored encrypted secrets.")
    parser.add_argument(
        "--old-key",
        default=None,
        help="Current ENCRYPTION_MASTER_KEY (prefer OLD_ENCRYPTION_MASTER_KEY env or prompt)",
    )
    parser.add_argument(
        "--new-key",
        default=None,
        help="New ENCRYPTION_MASTER_KEY, min 32 chars (prefer NEW_ENCRYPTION_MASTER_KEY env or prompt)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Decrypt and verify without committing changes")
    args = parser.parse_args()

    old_key = _resolve_key(args.old_key, "OLD_ENCRYPTION_MASTER_KEY", "Current ENCRYPTION_MASTER_KEY: ")
    new_key = _resolve_key(args.new_key, "NEW_ENCRYPTION_MASTER_KEY", "New ENCRYPTION_MASTER_KEY (min 32 chars): ")
    result = asyncio.run(rotate_master_key(old_key=old_key, new_key=new_key, dry_run=args.dry_run))
    mode = "DRY-RUN" if args.dry_run else "COMMITTED"
    print(f"[KEY ROTATION {mode}] {result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
