"""Shared fixtures for worker unit tests.

No stack needed: Redis is fakeredis, the database session and the document
processor are replaced by doubles, and backoff delays are zeroed.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

import fakeredis
import pytest
from worker_fakes import FakeProcessor

from worker import main as worker_main
from worker.main import Worker
from worker.settings import WorkerSettings


class _NullSession:
    async def __aenter__(self) -> _NullSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def settings() -> WorkerSettings:
    return WorkerSettings(
        queue_name="unit:intake",
        worker_max_retries=3,
        worker_concurrency=1,
        poll_timeout_seconds=1,
        outbox_relay_interval_seconds=1,
        metrics_enabled=False,
    )


@pytest.fixture
def redis_server() -> fakeredis.FakeServer:
    """One Redis shared by every worker in a test, like a real deployment."""
    return fakeredis.FakeServer()


@pytest.fixture
async def make_worker(
    settings: WorkerSettings,
    redis_server: fakeredis.FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Callable[[], Awaitable[Worker]]]:
    """Build workers on the shared Redis; each one is a separate process start."""
    # Retry delays are 1 s, 4 s, 15 s in production; zero them so the tests
    # observe the requeue without sleeping.
    monkeypatch.setattr(worker_main, "_BACKOFF_SECONDS", (0, 0, 0, 0, 0))
    built: list[Worker] = []

    async def build() -> Worker:
        instance = Worker(settings.model_copy())
        instance._redis = fakeredis.FakeAsyncRedis(server=redis_server, decode_responses=True)
        instance._processor = FakeProcessor()  # type: ignore[assignment]
        instance._sessionmaker = _NullSession  # type: ignore[assignment]
        await instance.register()
        built.append(instance)
        return instance

    yield build
    for instance in built:
        await instance._redis.aclose()


@pytest.fixture
async def worker(make_worker: Callable[[], Awaitable[Worker]]) -> Worker:
    return await make_worker()
