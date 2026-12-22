"""Retry, backoff and dead-letter behaviour of the consumer loop.

This is the evidence for the `worker_retries` risk area: a transient failure is
retried with an incremented attempt, an exhausted budget dead-letters instead
of dropping, and a message that cannot parse is never retried.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from worker_fakes import make_job

from securedox_shared import DocumentStatus, IntakeJob
from worker.main import Worker
from worker.ocr import OcrError
from worker.processor import DocumentNotVisibleError, DocumentProcessor, ProcessingOutcome


async def _drain_background_tasks() -> None:
    """Let the detached `_requeue_after` tasks finish."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
    if pending:
        await asyncio.wait(pending, timeout=2)


async def _queued(worker: Worker, name: str) -> list[str]:
    return list(await worker._redis.lrange(name, 0, -1))


async def test_document_not_visible_is_retried_with_the_next_attempt(worker: Worker) -> None:
    worker._processor.error = DocumentNotVisibleError("not committed yet")  # type: ignore[attr-defined]
    job = make_job()

    await worker._handle(job)
    await _drain_background_tasks()

    requeued = [IntakeJob.model_validate_json(raw) for raw in await _queued(worker, "unit:intake")]
    assert [(j.document_id, j.attempt) for j in requeued] == [(job.document_id, 2)]
    assert await _queued(worker, "unit:intake:dead") == []


async def test_transient_ocr_failure_is_retried(worker: Worker) -> None:
    worker._processor.error = OcrError("vendor timeout", kind="timeout")  # type: ignore[attr-defined]

    await worker._handle(make_job(attempt=2))
    await _drain_background_tasks()

    requeued = [IntakeJob.model_validate_json(raw) for raw in await _queued(worker, "unit:intake")]
    assert [j.attempt for j in requeued] == [3]


async def test_unexpected_exception_is_retried_not_dropped(worker: Worker) -> None:
    worker._processor.error = RuntimeError("database blip")  # type: ignore[attr-defined]

    await worker._handle(make_job())
    await _drain_background_tasks()

    assert len(await _queued(worker, "unit:intake")) == 1


@pytest.mark.parametrize(
    "error",
    [DocumentNotVisibleError("never committed"), OcrError("down", kind="timeout")],
)
async def test_exhausted_retry_budget_dead_letters_instead_of_dropping(
    worker: Worker, error: Exception
) -> None:
    worker._processor.error = error  # type: ignore[attr-defined]
    job = make_job(attempt=3)  # worker_max_retries is 3

    await worker._handle(job)
    await _drain_background_tasks()

    assert await _queued(worker, "unit:intake") == []
    dead = await _queued(worker, "unit:intake:dead")
    assert [json.loads(raw)["document_id"] for raw in dead] == [str(job.document_id)]


async def test_successful_job_is_not_requeued(worker: Worker) -> None:
    job = make_job()
    worker._processor.outcome = ProcessingOutcome(  # type: ignore[attr-defined]
        job.document_id, DocumentStatus.REVIEW_REQUIRED, 0.01
    )

    await worker._handle(job)
    await _drain_background_tasks()

    assert await _queued(worker, "unit:intake") == []
    assert await _queued(worker, "unit:intake:dead") == []


async def test_poison_message_goes_straight_to_the_dead_letter_queue(worker: Worker) -> None:
    raw = '{"document_id": "not-a-uuid"}'

    assert await worker._parse(raw) is None

    assert await _queued(worker, "unit:intake:dead") == [raw]
    assert worker._processor.seen == []  # type: ignore[attr-defined]


async def test_backoff_grows_with_each_attempt(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    delays: list[int] = []

    async def record(job: IntakeJob, delay: int) -> None:
        delays.append(delay)

    from worker import main as worker_main

    monkeypatch.setattr(worker_main, "_BACKOFF_SECONDS", (1, 4, 15, 60, 120))
    monkeypatch.setattr(worker, "_requeue_after", record)
    worker._settings.worker_max_retries = 5

    for attempt in (1, 2, 3, 4):
        await worker._retry(make_job(attempt=attempt), reason="timeout")
    await _drain_background_tasks()

    assert delays == [1, 4, 15, 60]


# --- the processor's visibility backstop ------------------------------------


@pytest.fixture
def processor() -> DocumentProcessor:
    instance = DocumentProcessor(storage=AsyncMock(), ocr=AsyncMock(), rules=AsyncMock())
    instance._load = AsyncMock(return_value=None)  # type: ignore[method-assign]
    return instance


async def test_fresh_job_for_a_missing_row_is_retried(processor: DocumentProcessor) -> None:
    with pytest.raises(DocumentNotVisibleError):
        await processor.process(AsyncMock(), make_job(age=timedelta(seconds=2)))


async def test_stale_job_for_a_missing_row_is_dropped_not_retried(
    processor: DocumentProcessor,
) -> None:
    job = make_job(age=timedelta(minutes=6))

    outcome = await processor.process(AsyncMock(), job)

    assert outcome.status is DocumentStatus.FAILED
    assert outcome.document_id == job.document_id


async def test_naive_enqueue_time_is_read_as_utc(processor: DocumentProcessor) -> None:
    job = make_job(age=timedelta(seconds=1))
    naive = job.model_copy(update={"enqueued_at": job.enqueued_at.replace(tzinfo=None)})

    with pytest.raises(DocumentNotVisibleError):
        await processor.process(AsyncMock(), naive)


# --- the outbox relay loop --------------------------------------------------


async def test_relay_pass_survives_a_database_failure(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    from worker import main as worker_main

    monkeypatch.setattr(
        worker_main.outbox, "publish_pending", AsyncMock(side_effect=OSError("db down"))
    )

    assert await worker.relay_once(AsyncMock()) == 0


async def test_relay_loop_runs_until_stop_is_requested(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    from worker import main as worker_main

    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker_main.outbox, "publish_pending", publish)

    task = asyncio.create_task(worker._relay_outbox())
    await asyncio.sleep(0.05)
    worker.request_stop()
    await asyncio.wait_for(task, timeout=3)

    assert publish.await_count >= 1
    assert uuid.UUID(str(make_job().document_id))  # sanity: job factory stays valid
