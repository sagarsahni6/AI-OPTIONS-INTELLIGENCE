from __future__ import annotations

import os
from collections.abc import AsyncGenerator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("TRADING_MODE", "OFFLINE")
os.environ.setdefault("LIVE_EXECUTION_ENABLED", "false")
os.environ["BROKER_ADAPTER"] = "mock"
os.environ["NVIDIA_API_KEY"] = ""
os.environ["ANGEL_API_KEY"] = ""
os.environ["ANGEL_CLIENT_ID"] = ""
os.environ["ANGEL_PASSWORD"] = ""
os.environ["ANGEL_TOTP_SECRET"] = ""
os.environ.setdefault("JWT_SECRET_KEY", "test_jwt_secret_key_with_sufficient_length_12345")
os.environ.setdefault("ENCRYPTION_MASTER_KEY", "test_encryption_master_key_with_sufficient_length")

import app.models  # noqa: F401
from app.core.config import clear_runtime_overrides, get_settings
from app.database.base import Base
from app.database.session import get_db_session
from app.main import create_app


@pytest.fixture
async def test_session_factory(tmp_path):
    db_file = tmp_path / "test_suite.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    engine = create_async_engine(db_url, future=True)

    # Mirror production SQLite pragmas (app/database/session.py) so concurrent
    # first-call tests exercise the same locking behaviour as the real app.
    from sqlalchemy import event

    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite_pragmas(dbapi_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
async def db_session(test_session_factory) -> AsyncGenerator[AsyncSession, None]:
    async with test_session_factory() as session:
        yield session


@pytest.fixture
async def client(test_session_factory) -> AsyncGenerator[AsyncClient, None]:
    get_settings.cache_clear()
    app = create_app()

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with test_session_factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db_session] = override_get_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _reset_global_state():
    """Isolate process-global broker/settings state between tests.

    The broker-adapter singleton (primed per user in LIVE flows) and
    runtime settings overrides otherwise leak across tests, making later
    tests hit a real Angel adapter primed by an earlier test.
    """
    from app.brokers.factory import reset_broker_adapter

    reset_broker_adapter()
    clear_runtime_overrides()
    get_settings.cache_clear()
    yield
    reset_broker_adapter()
    clear_runtime_overrides()
    get_settings.cache_clear()


_CI_FAILURES: list[str] = []


def pytest_runtest_logreport(report) -> None:  # noqa: ANN001 - temporary CI diagnostic
    if report.failed:
        _CI_FAILURES.append(report.nodeid)


def pytest_terminal_summary(terminalreporter) -> None:  # noqa: ANN001 - temporary CI diagnostic
    for nodeid in _CI_FAILURES:
        terminalreporter.write_line(f"::error title=PYTEST_FAILURE::{nodeid}")
