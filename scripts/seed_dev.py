from __future__ import annotations

import asyncio
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole, get_settings
from app.core.security import hash_password
from app.database.base import Base
from app.database.session import get_engine, get_session_factory
from app.market_data.ingestion.service import MarketDataService
from app.models.paper import PaperAccount
from app.models.risk import RiskProfile
from app.models.user import User
from app.strategies.registry import sync_strategy_catalog


def _guard_environment() -> str:
    """Refuse to seed anywhere that is not an explicit local/test database.

    This script creates an ADMIN account, so it must never run against a
    staging/production database or a remote host by accident.
    """
    settings = get_settings()
    if settings.environment in {"staging", "production"}:
        raise SystemExit(
            f"seed_dev.py refuses to run with ENVIRONMENT={settings.environment}: "
            "it creates an ADMIN account and is for local development only."
        )
    db_url = settings.database_url
    local_markers = ("sqlite", "@localhost", "@127.0.0.1", "@postgres:", "@host.docker.internal")
    if not any(marker in db_url for marker in local_markers) and os.environ.get("ALLOW_DEV_SEED") != "true":
        raise SystemExit(
            "seed_dev.py: DATABASE_URL does not look local. Set ALLOW_DEV_SEED=true "
            "only if you are certain this is a throwaway development database."
        )
    password = os.environ.get("SEED_ADMIN_PASSWORD", "").strip()
    if password:
        if len(password) < 16:
            raise SystemExit("SEED_ADMIN_PASSWORD must be at least 16 characters.")
        return password
    generated = secrets.token_urlsafe(18)
    print("SEED_ADMIN_PASSWORD not set; generated a one-time dev admin password:")
    print(f"  {generated}")
    print("Store it now - it will not be shown again. Change it after first login.")
    return generated


async def seed() -> None:
    seed_password = _guard_environment()
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = get_session_factory()
    async with factory() as db:
        from sqlalchemy import select

        existing = await db.scalar(select(User).where(User.username == "admin_trader"))
        if existing is None:
            user = User(
                email="admin@aioptions.local",
                username="admin_trader",
                full_name="Local Admin Trader",
                password_hash=hash_password(seed_password),
                role=UserRole.ADMIN.value,
                is_active=True,
            )
            db.add(user)
            await db.flush()
            db.add(RiskProfile(user_id=user.id))
            db.add(PaperAccount(user_id=user.id))
            await db.commit()
            print("Created local dev user: admin_trader (rotate the password after first login)")
        await MarketDataService(get_broker_adapter()).sync_instruments(db)
        await sync_strategy_catalog(db)
        print("Synced instruments & strategy catalog.")


if __name__ == "__main__":
    asyncio.run(seed())
