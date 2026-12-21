"""Shared fixtures for worker unit tests.

No stack needed: Redis is fakeredis, the database session and the document
processor are replaced by doubles, and backoff delays are zeroed.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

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
async def worker(
    settings: WorkerSettings, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Worker]:
    # Retry delays are 1 s, 4 s, 15 s in production; zero them so the tests
    # observe the requeue without sleeping.
    monkeypatch.setattr(worker_main, "_BACKOFF_SECONDS", (0, 0, 0, 0, 0))
    instance = Worker(settings)
    instance._redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    instance._processor = FakeProcessor()  # type: ignore[assignment]
    instance._sessionmaker = _NullSession  # type: ignore[assignment]
    yield instance
    await instance._redis.aclose()
