"""Async engine and session lifecycle.

One engine per process, created lazily so importing `app.db` in a unit test
does not open a socket. A statement timeout is applied at connect time: a
runaway query in a request handler should fail fast and surface as a 500 with
a correlation id, not hold a connection until the pool starves.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

#: Key in `session.info` holding callbacks to run once the request commits.
_AFTER_COMMIT_KEY = "securedox.after_commit"

AfterCommitCallback = Callable[[], Awaitable[None]]

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None
#: Overrides `service_name` as this process's Postgres application_name.
_application_name: str | None = None

#: Postgres truncates application_name to 63 bytes (NAMEDATALEN - 1).
APPLICATION_NAME_MAX = 63


def set_application_name(name: str) -> None:
    """Name this process's database sessions in pg_stat_activity.

    The worker passes its consumer id, so a worker that reaps a dead consumer
    can find and end that consumer's sessions. Takes effect only if called
    before the engine is created; the engine keeps the name it was built with.
    """
    global _application_name
    if _engine is None:
        _application_name = name[:APPLICATION_NAME_MAX]


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        server_settings = {
            "application_name": _application_name or settings.service_name,
            "statement_timeout": str(settings.db_statement_timeout_ms),
        }
        if settings.db_idle_in_transaction_timeout_ms > 0:
            server_settings["idle_in_transaction_session_timeout"] = str(
                settings.db_idle_in_transaction_timeout_ms
            )
        _engine = create_async_engine(
            str(settings.database_url),
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,
            # Hand out the most recently used connection. With FIFO, light
            # traffic rotates through every pooled connection, so a burst's
            # connections all reach pool_recycle together and get replaced one
            # after another, each with a cold statement cache (about 35 round
            # trips; ~7 s per request with 200 ms to the database, measured by
            # tests/scale). LIFO keeps a few warm connections in use and lets
            # the spares sit idle.
            pool_use_lifo=True,
            # Recycle below the typical 5-minute proxy idle timeout so we never
            # hand out a connection the network has already dropped.
            pool_recycle=280,
            echo=False,
            connect_args={"server_settings": server_settings},
        )
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(
            bind=get_engine(),
            expire_on_commit=False,
            autoflush=False,
        )
    return _sessionmaker


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one transaction per request.

    Commit on success, roll back on any exception. Handlers therefore never
    call `commit()` themselves, which is what keeps a partially-written audit
    trail impossible.
    """
    async with get_sessionmaker()() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            discard_after_commit(session)
            await session.rollback()
            raise
        await run_after_commit(session)


def call_after_commit(session: AsyncSession, callback: AfterCommitCallback) -> None:
    """Run `callback` once this session's transaction has committed.

    For side effects outside the database that must never be visible before
    the data they describe, such as publishing a queue message. Callbacks are
    dropped if the transaction rolls back.
    """
    session.info.setdefault(_AFTER_COMMIT_KEY, []).append(callback)


def discard_after_commit(session: AsyncSession) -> None:
    """Forget pending callbacks: the transaction they belonged to is gone."""
    session.info.pop(_AFTER_COMMIT_KEY, None)


async def run_after_commit(session: AsyncSession) -> None:
    """Run and clear the callbacks registered with `call_after_commit`.

    The commit has already happened, so a failing callback must not turn the
    request into an error: the data is durable and the caller's operation
    succeeded. Each callback is responsible for leaving a recoverable state
    (the outbox relay retries an unpublished message), and a failure is logged.
    """
    callbacks: list[AfterCommitCallback] = session.info.pop(_AFTER_COMMIT_KEY, [])
    for callback in callbacks:
        try:
            await callback()
        except Exception as exc:
            logger.warning("after_commit_callback_failed", error_type=type(exc).__name__)


async def dispose_engine() -> None:
    """Close the pool on shutdown so containers stop without hanging."""
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None
