"""At-least-once delivery: a job the worker has taken is never only in memory.

Evidence for the `worker_retries` risk area, next to test_worker_retries.py.
Two workers on one Redis stand in for a worker and its replacement after a
crash or a restart. tests/chaos/test_worker_crash.py proves the same against
the real stack with SIGKILL.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest
from worker_fakes import make_job

from securedox_shared import DocumentStatus, IntakeJob
from worker import main as worker_main
from worker.main import Worker
from worker.ocr import OcrError
from worker.processor import ProcessingOutcome
from worker.settings import WorkerSettings

MakeWorker = Callable[[], Awaitable[Worker]]

INTAKE = "unit:intake"
DELAYED = "unit:intake:delayed"
DEAD = "unit:intake:dead"


async def _list(worker: Worker, name: str) -> list[str]:
    return list(await worker._redis.lrange(name, 0, -1))


def _succeed(worker: Worker, job: IntakeJob) -> None:
    worker._processor.outcome = ProcessingOutcome(  # type: ignore[attr-defined]
        job.document_id, DocumentStatus.REVIEW_REQUIRED, 0.01
    )


async def _enqueue(worker: Worker, job: IntakeJob) -> str:
    raw = job.model_dump_json()
    await worker._redis.rpush(INTAKE, raw)
    return raw


# --- taking and releasing ---------------------------------------------------


async def test_a_taken_job_stays_in_redis_until_it_is_finished(worker: Worker) -> None:
    job = make_job()
    raw = await _enqueue(worker, job)

    taken = await worker._take()

    assert taken == raw
    assert await _list(worker, INTAKE) == []
    assert await _list(worker, worker._processing) == [raw]

    _succeed(worker, job)
    await worker._handle(job, taken)

    assert await _list(worker, worker._processing) == []
    assert await _list(worker, INTAKE) == []


async def test_a_retry_leaves_processing_and_enters_the_delayed_set_together(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_main, "_BACKOFF_SECONDS", (30, 30, 30, 30, 30))
    job = make_job()
    await _enqueue(worker, job)
    taken = await worker._take()
    worker._processor.error = OcrError("vendor timeout", kind="timeout")  # type: ignore[attr-defined]

    await worker._handle(job, taken)

    assert await _list(worker, worker._processing) == []
    scheduled = await worker._redis.zrange(DELAYED, 0, -1)
    assert [IntakeJob.model_validate_json(raw).attempt for raw in scheduled] == [2]
    # Not due for 30 s, so a promotion pass leaves it where it is.
    assert await worker.promote_due_retries() == 0
    assert await _list(worker, INTAKE) == []


async def test_promotion_moves_only_due_retries(worker: Worker) -> None:
    await worker._redis.zadd(DELAYED, {"due-1": 100.0, "due-2": 200.0, "later": 300.0})

    assert await worker.promote_due_retries(now=250.0) == 2

    assert await _list(worker, INTAKE) == ["due-1", "due-2"]
    assert await worker._redis.zrange(DELAYED, 0, -1) == ["later"]


async def test_dead_lettering_releases_the_taken_job(worker: Worker) -> None:
    job = make_job(attempt=3)  # worker_max_retries is 3
    await _enqueue(worker, job)
    taken = await worker._take()
    worker._processor.error = OcrError("down", kind="timeout")  # type: ignore[attr-defined]

    await worker._handle(job, taken)

    assert await _list(worker, worker._processing) == []
    assert await _list(worker, DEAD) == [job.model_dump_json()]


async def test_a_poison_message_is_released_when_dead_lettered(worker: Worker) -> None:
    await worker._redis.rpush(INTAKE, "not json")
    taken = await worker._take()

    assert await worker._parse(str(taken)) is None

    assert await _list(worker, worker._processing) == []
    assert await _list(worker, DEAD) == ["not json"]


async def test_a_redis_error_while_releasing_is_retried_not_treated_as_a_failure(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = make_job()
    await _enqueue(worker, job)
    taken = await worker._take()
    _succeed(worker, job)
    real_finish = worker._finish
    finish = AsyncMock(side_effect=[ConnectionError("redis blip"), None])

    async def flaky(*args: object, **kwargs: object) -> None:
        await finish(*args, **kwargs)
        if finish.await_count == 2:
            await real_finish(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(worker, "_finish", flaky)
    sleeps: list[float] = []

    async def no_wait(awaitable: Awaitable[object], **kwargs: float) -> None:
        sleeps.append(kwargs["timeout"])
        awaitable.close()  # type: ignore[attr-defined]
        raise TimeoutError

    monkeypatch.setattr(worker_main.asyncio, "wait_for", no_wait)

    await worker._handle(job, taken)

    assert finish.await_count == 2
    assert sleeps == [2]
    assert await _list(worker, worker._processing) == []
    # Released as finished: not retried, not dead-lettered.
    assert await worker._redis.zcard(DELAYED) == 0
    assert await _list(worker, DEAD) == []


# --- crashes and restarts ---------------------------------------------------


async def test_a_job_in_flight_survives_a_worker_crash(make_worker: MakeWorker) -> None:
    crashed = await make_worker()
    job = make_job()
    raw = await _enqueue(crashed, job)
    assert await crashed._take() == raw

    # SIGKILL: no finish, no deregister; the heartbeat key simply expires.
    await crashed._redis.delete(crashed._settings.heartbeat_key(crashed.consumer_id))

    replacement = await make_worker()
    assert await replacement.reap_dead_consumers() == 1

    assert await _list(replacement, INTAKE) == [raw]
    assert await _list(replacement, crashed._processing) == []
    members = await replacement._redis.smembers("unit:intake:consumers")
    assert crashed.consumer_id not in members

    # The replacement processes it, with the attempt count unchanged: a crash
    # is not the job's fault and does not spend its retry budget.
    taken = await replacement._take()
    assert IntakeJob.model_validate_json(str(taken)).attempt == job.attempt
    _succeed(replacement, job)
    await replacement._handle(job, taken)
    assert await _list(replacement, replacement._processing) == []


class _RecordingSession:
    """Stands in for a database session: records each statement it runs."""

    def __init__(self, on_execute: Callable[[str, dict[str, object]], Awaitable[int]]) -> None:
        self._on_execute = on_execute

    async def __aenter__(self) -> _RecordingSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, statement: object, params: dict[str, object]) -> object:
        ended = await self._on_execute(str(statement), params)
        result = MagicMock()
        result.scalar_one.return_value = ended
        return result

    async def commit(self) -> None:
        return None


async def test_reaping_ends_the_dead_consumers_db_sessions_before_requeueing(
    make_worker: MakeWorker,
) -> None:
    # A cut-off worker's session can hold row locks that no Postgres timeout
    # releases (left mid-protocol behind a live proxy). The survivor must end
    # those sessions before it hands the jobs to anyone, or they block on them.
    dead = await make_worker()
    raw = await _enqueue(dead, make_job())
    assert await dead._take() == raw
    await dead._redis.delete(dead._settings.heartbeat_key(dead.consumer_id))
    survivor = await make_worker()
    calls: list[tuple[str, dict[str, object], list[str]]] = []

    async def record(sql: str, params: dict[str, object]) -> int:
        calls.append((sql, params, await _list(survivor, dead._processing)))
        return 2

    survivor._sessionmaker = lambda: _RecordingSession(record)  # type: ignore[assignment]

    assert await survivor.reap_dead_consumers() == 1

    assert len(calls) == 1
    sql, params, still_processing = calls[0]
    assert "pg_terminate_backend" in sql
    assert params == {"name": f"securedox-worker:{dead.consumer_id}"}
    assert still_processing == [raw], "sessions must be ended before the jobs move"
    assert await _list(survivor, INTAKE) == [raw]


async def test_reaping_still_requeues_when_the_database_is_down(make_worker: MakeWorker) -> None:
    dead = await make_worker()
    raw = await _enqueue(dead, make_job())
    await dead._take()
    await dead._redis.delete(dead._settings.heartbeat_key(dead.consumer_id))
    survivor = await make_worker()

    async def unreachable(sql: str, params: dict[str, object]) -> int:
        raise ConnectionRefusedError("database down")

    survivor._sessionmaker = lambda: _RecordingSession(unreachable)  # type: ignore[assignment]

    assert await survivor.reap_dead_consumers() == 1
    assert await _list(survivor, INTAKE) == [raw]


def test_a_consumers_db_name_fits_postgres_application_name() -> None:
    long_id = "pod-" + "x" * 80
    name = WorkerSettings.db_application_name(long_id)
    assert len(name) == 63
    assert name.startswith("securedox-worker:pod-")


async def test_a_live_workers_jobs_are_never_reaped(make_worker: MakeWorker) -> None:
    busy = await make_worker()
    raw = await _enqueue(busy, make_job())
    await busy._take()

    other = await make_worker()

    assert await other.reap_dead_consumers() == 0
    assert await _list(busy, busy._processing) == [raw]


async def test_a_reaped_worker_rejoins_on_its_next_heartbeat(make_worker: MakeWorker) -> None:
    # A partition: the heartbeat lapses, another worker reaps this one and
    # drops it from the registry, then the network comes back.
    cut_off = await make_worker()
    await cut_off._redis.delete(cut_off._settings.heartbeat_key(cut_off.consumer_id))
    survivor = await make_worker()
    await survivor.reap_dead_consumers()
    assert cut_off.consumer_id not in await survivor._redis.smembers("unit:intake:consumers")

    await cut_off.heartbeat()

    # Registered again, so a later crash of this worker is still recovered.
    assert cut_off.consumer_id in await survivor._redis.smembers("unit:intake:consumers")
    raw = await _enqueue(cut_off, make_job())
    assert await cut_off._take() == raw
    await cut_off._redis.delete(cut_off._settings.heartbeat_key(cut_off.consumer_id))
    assert await survivor.reap_dead_consumers() == 1


async def test_a_retry_survives_a_worker_restart(make_worker: MakeWorker) -> None:
    old = await make_worker()
    job = make_job()
    await _enqueue(old, job)
    taken = await old._take()
    old._processor.error = OcrError("vendor timeout", kind="timeout")  # type: ignore[attr-defined]
    await old._handle(job, taken)
    await old.deregister()  # the restart

    new = await make_worker()
    assert await new.promote_due_retries() == 1

    requeued = [IntakeJob.model_validate_json(raw) for raw in await _list(new, INTAKE)]
    assert [(j.document_id, j.attempt) for j in requeued] == [(job.document_id, 2)]


async def test_clean_shutdown_requeues_anything_left_in_flight(worker: Worker) -> None:
    raw = await _enqueue(worker, make_job())
    await worker._take()

    await worker.deregister()

    assert await _list(worker, INTAKE) == [raw]
    assert await _list(worker, worker._processing) == []
    assert not await worker._redis.exists(worker._settings.heartbeat_key(worker.consumer_id))
    assert worker.consumer_id not in await worker._redis.smembers("unit:intake:consumers")


async def test_maintenance_survives_a_redis_failure(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "heartbeat", AsyncMock(side_effect=ConnectionError("down")))

    await worker.maintain_once()  # must not raise


async def test_maintenance_loop_heartbeats_and_promotes_until_stopped(worker: Worker) -> None:
    await worker._redis.zadd(DELAYED, {"due": 0.0})
    await worker._redis.delete(worker._settings.heartbeat_key(worker.consumer_id))

    task = asyncio.create_task(worker._maintain())
    await asyncio.sleep(0.05)
    worker.request_stop()
    await asyncio.wait_for(task, timeout=3)

    assert await _list(worker, INTAKE) == ["due"]
    ttl = await worker._redis.ttl(worker._settings.heartbeat_key(worker.consumer_id))
    assert 0 < ttl <= worker._settings.consumer_heartbeat_ttl_seconds
