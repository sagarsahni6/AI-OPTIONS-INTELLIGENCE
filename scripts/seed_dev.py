from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.core.security import hash_password
from app.database.base import Base
from app.database.session import get_engine, get_session_factory
from app.market_data.ingestion.service import MarketDataService
from app.models.paper import PaperAccount
from app.models.risk import RiskProfile
from app.models.user import User
from app.strategies.registry import sync_strategy_catalog


async def seed() -> None:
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
                password_hash=hash_password("ChangeMeAdmin#2026"),
                role=UserRole.ADMIN.value,
                is_active=True,
            )
            db.add(user)
            await db.flush()
            db.add(RiskProfile(user_id=user.id))
            db.add(PaperAccount(user_id=user.id))
            await db.commit()
            print("Created local dev user: admin_trader (please rotate password)")
        await MarketDataService(get_broker_adapter()).sync_instruments(db)
        await sync_strategy_catalog(db)
        print("Synced instruments & strategy catalog.")


if __name__ == "__main__":
    asyncio.run(seed())
