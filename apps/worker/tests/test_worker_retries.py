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
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from worker_fakes import make_job

from securedox_observability import metrics
from securedox_shared import DocumentStatus, IntakeJob
from worker.main import Worker
from worker.ocr import OcrError
from worker.processor import DocumentNotVisibleError, DocumentProcessor, ProcessingOutcome


async def _promote(worker: Worker) -> None:
    """Move retries that are due (all of them: backoff is zeroed) onto the queue."""
    await worker.promote_due_retries()


async def _queued(worker: Worker, name: str) -> list[str]:
    return list(await worker._redis.lrange(name, 0, -1))


async def test_document_not_visible_is_retried_with_the_next_attempt(worker: Worker) -> None:
    worker._processor.error = DocumentNotVisibleError("not committed yet")  # type: ignore[attr-defined]
    job = make_job()

    await worker._handle(job)
    await _promote(worker)

    requeued = [IntakeJob.model_validate_json(raw) for raw in await _queued(worker, "unit:intake")]
    assert [(j.document_id, j.attempt) for j in requeued] == [(job.document_id, 2)]
    assert await _queued(worker, "unit:intake:dead") == []


async def test_transient_ocr_failure_is_retried(worker: Worker) -> None:
    worker._processor.error = OcrError("vendor timeout", kind="timeout")  # type: ignore[attr-defined]

    await worker._handle(make_job(attempt=2))
    await _promote(worker)

    requeued = [IntakeJob.model_validate_json(raw) for raw in await _queued(worker, "unit:intake")]
    assert [j.attempt for j in requeued] == [3]


async def test_unexpected_exception_is_retried_not_dropped(worker: Worker) -> None:
    worker._processor.error = RuntimeError("database blip")  # type: ignore[attr-defined]

    await worker._handle(make_job())
    await _promote(worker)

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
    await _promote(worker)

    assert await _queued(worker, "unit:intake") == []
    dead = await _queued(worker, "unit:intake:dead")
    assert [json.loads(raw)["document_id"] for raw in dead] == [str(job.document_id)]


async def test_successful_job_is_not_requeued(worker: Worker) -> None:
    job = make_job()
    worker._processor.outcome = ProcessingOutcome(  # type: ignore[attr-defined]
        job.document_id, DocumentStatus.REVIEW_REQUIRED, 0.01
    )

    await worker._handle(job)
    await _promote(worker)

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
    from worker import main as worker_main

    monkeypatch.setattr(worker_main, "_BACKOFF_SECONDS", (1, 4, 15, 60, 120))
    monkeypatch.setattr(worker_main.time, "time", lambda: 1_000_000.0)
    worker._settings.worker_max_retries = 5

    for attempt in (1, 2, 3, 4):
        await worker._retry(make_job(attempt=attempt), reason="timeout")

    scheduled = await worker._redis.zrange("unit:intake:delayed", 0, -1, withscores=True)
    waits = {
        IntakeJob.model_validate_json(raw).attempt: due - 1_000_000.0 for raw, due in scheduled
    }
    # Each wait is its base (1, 4, 15, 60 s) with +/-50% jitter.
    for next_attempt, base in {2: 1, 3: 4, 4: 15, 5: 60}.items():
        assert 0.5 * base <= waits[next_attempt] <= 1.5 * base, (next_attempt, waits)
    # Nothing is on the queue until its backoff has elapsed.
    assert await _queued(worker, "unit:intake") == []


def test_jitter_spreads_retries_that_failed_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """200 jobs failing at once must not all come back in the same second."""
    import random

    from worker import main as worker_main

    monkeypatch.setattr(worker_main, "_BACKOFF_SECONDS", (1, 4, 15, 60, 120))
    rng = random.Random(1234)  # noqa: S311 - seeded so the assertion is not flaky
    waits = [worker_main.backoff_delay(3, rng) for _ in range(200)]

    assert min(waits) >= 7.5 and max(waits) <= 22.5
    per_second: dict[int, int] = {}
    for wait in waits:
        per_second[int(wait)] = per_second.get(int(wait), 0) + 1
    # Without jitter all 200 land in one second (peak/mean = 200 / 1).
    # With +/-50% they spread over ~15 one-second buckets.
    assert len(per_second) >= 12
    assert max(per_second.values()) <= 200 * 0.15


def test_jitter_keeps_the_mean_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    import random

    from worker import main as worker_main

    monkeypatch.setattr(worker_main, "_BACKOFF_SECONDS", (1, 4, 15, 60, 120))
    rng = random.Random(99)  # noqa: S311 - seeded test RNG
    waits = [worker_main.backoff_delay(4, rng) for _ in range(5000)]

    assert abs(sum(waits) / len(waits) - 60) < 1.5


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


# --- securedox_job_retries_total counts retries, not failures ----------------


def _retries(reason: str) -> float:
    value = metrics.REGISTRY.get_sample_value("securedox_job_retries_total", {"reason": reason})
    return value or 0.0


async def test_a_transient_ocr_failure_is_not_counted_as_a_retry_by_the_processor() -> None:
    # The consumer decides whether a failure becomes a retry or a dead letter,
    # so only the consumer counts retries. Counting here too doubled the metric.
    processor = DocumentProcessor(storage=AsyncMock(), ocr=AsyncMock(), rules=AsyncMock())
    processor._ocr.name = "vendor"
    processor._load = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(status=DocumentStatus.QUEUED, id=uuid.uuid4())
    )
    processor._fetch_and_verify = AsyncMock(return_value=b"%PDF")  # type: ignore[method-assign]
    processor._extract = AsyncMock(  # type: ignore[method-assign]
        side_effect=OcrError("vendor down", kind="unit_transport")
    )
    before = _retries("unit_transport")

    with pytest.raises(OcrError):
        await processor.process(AsyncMock(), make_job())

    assert _retries("unit_transport") == before


async def test_three_failed_attempts_count_two_retries(worker: Worker) -> None:
    # Attempts 1 and 2 are retried; attempt 3 exhausts the budget (3) and is
    # dead-lettered, which is not a retry.
    worker._processor.error = OcrError("down", kind="unit_budget")  # type: ignore[attr-defined]
    before = _retries("unit_budget")

    for attempt in (1, 2, 3):
        await worker._handle(make_job(attempt=attempt))

    assert _retries("unit_budget") == before + 2
    assert len(await _queued(worker, "unit:intake:dead")) == 1
