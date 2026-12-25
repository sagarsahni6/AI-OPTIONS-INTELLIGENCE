from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings

_engine: AsyncEngine | None = None
_telemetry_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _attach_sqlite_pragmas(engine: AsyncEngine, *, busy_timeout_ms: int = 30000) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite_pragmas(dbapi_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        kwargs: dict[str, object] = {
            "echo": settings.debug,
            "future": True,
        }
        is_sqlite = settings.database_url.startswith("sqlite")
        if is_sqlite:
            kwargs["connect_args"] = {"timeout": 30}
            if ":memory:" not in settings.database_url:
                kwargs["pool_size"] = 25
                kwargs["max_overflow"] = 20
                kwargs["pool_timeout"] = 15
        else:
            kwargs["pool_pre_ping"] = True
            kwargs["pool_size"] = 10
            kwargs["max_overflow"] = 20
        _engine = create_async_engine(settings.database_url, **kwargs)
        if is_sqlite:
            _attach_sqlite_pragmas(_engine, busy_timeout_ms=30000)

    return _engine


def get_telemetry_engine() -> AsyncEngine | None:
    """Dedicated small SQLite engine for best-effort telemetry writes.

    Isolates background cache/snapshot persistence from the main HTTP request
    ``QueuePool`` so saturated request handlers can never deadlock against
    ``_SQLITE_WRITE_LOCKS``.
    """
    global _telemetry_engine
    settings = get_settings()
    if not settings.database_url.startswith("sqlite") or ":memory:" in settings.database_url:
        return None
    if _telemetry_engine is None:
        _telemetry_engine = create_async_engine(
            settings.database_url,
            echo=False,
            future=True,
            connect_args={"timeout": 5},
            pool_size=3,
            max_overflow=2,
            pool_timeout=5,
        )
        _attach_sqlite_pragmas(_telemetry_engine, busy_timeout_ms=2000)
    return _telemetry_engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
    return _session_factory


def reset_engine() -> None:
    global _engine, _telemetry_engine, _session_factory
    _engine = None
    _telemetry_engine = None
    _session_factory = None


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
