"""Queue-depth gauges and the stuck-document recovery tool.

The database queries are exercised against Postgres by
tests/chaos/test_stuck_document_recovery.py; here the session is a fake and
the point is the decisions: what counts as live, what gets re-staged, and
that a dry run writes nothing.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from worker_fakes import make_job

from app.models import OutboxMessage
from securedox_observability import metrics
from securedox_shared import DocumentStatus, DocumentType, IntakeJob
from worker import recovery
from worker.main import Worker
from worker.settings import WorkerSettings


def _gauge(name: Any, **labels: str) -> float:
    return float(name.labels(**labels)._value.get())


# --- queue depth -------------------------------------------------------------


async def test_queue_depth_counts_every_part_of_the_pipeline(worker: Worker) -> None:
    redis = worker._redis
    for _ in range(3):
        await redis.rpush("unit:intake", make_job().model_dump_json())
    await redis.zadd("unit:intake:delayed", {make_job(attempt=2).model_dump_json(): 1.0})
    await redis.rpush(worker._processing, make_job().model_dump_json())
    await redis.rpush("unit:intake:dead", make_job().model_dump_json())

    depths = await worker.publish_queue_depths()

    assert depths == {"intake": 3, "delayed": 1, "processing": 1, "dead": 1}
    assert _gauge(metrics.queue_depth, queue="intake") == 3
    assert _gauge(metrics.queue_depth, queue="delayed") == 1
    assert _gauge(metrics.queue_depth, queue="processing") == 1
    assert _gauge(metrics.queue_depth, queue="dead") == 1


async def test_queue_depth_is_refreshed_by_the_maintenance_pass(worker: Worker) -> None:
    await worker._redis.rpush("unit:intake", make_job().model_dump_json())
    await worker.maintain_once()
    assert _gauge(metrics.queue_depth, queue="intake") == 1

    await worker._redis.delete("unit:intake")
    await worker.maintain_once()
    assert _gauge(metrics.queue_depth, queue="intake") == 0


# --- stuck documents: the gauge ---------------------------------------------


async def test_stuck_check_runs_at_most_once_per_interval(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def fake_count(_session: object, *, older_than_seconds: int) -> dict[str, int]:
        calls.append(older_than_seconds)
        return {"EXTRACTING": 2, "QUEUED": 0, "RECEIVED": 0, "VALIDATING": 0}

    monkeypatch.setattr("worker.main.count_stuck", fake_count)
    worker._settings.stuck_check_interval_seconds = 60

    assert await worker.publish_stuck_documents(now=1000.0) is not None
    assert await worker.publish_stuck_documents(now=1030.0) is None  # inside the interval
    assert await worker.publish_stuck_documents(now=1061.0) is not None

    assert calls == [worker._settings.stuck_document_after_seconds] * 2
    assert _gauge(metrics.documents_stuck, status="EXTRACTING") == 2


async def test_a_failing_stuck_check_does_not_stop_maintenance(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_args: object, **_kwargs: object) -> dict[str, int]:
        raise ConnectionError("postgres is down")

    monkeypatch.setattr("worker.main.count_stuck", broken)
    await worker._redis.rpush("unit:intake", make_job().model_dump_json())

    await worker.maintain_once()  # must not raise

    assert _gauge(metrics.queue_depth, queue="intake") == 1


# --- stuck documents: recovery ----------------------------------------------


def _document(status: DocumentStatus = DocumentStatus.EXTRACTING) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id="acme-lending",
        document_type=DocumentType.LOAN,
        storage_key="acme-lending/x.pdf",
        mime_type="application/pdf",
        checksum_sha256="c" * 64,
        correlation_id="unit-correlation-0002",
        status=status,
        updated_at=datetime.now(UTC) - timedelta(hours=2),
    )


def _session() -> MagicMock:
    session = MagicMock(name="AsyncSession")
    session.added = []
    session.add.side_effect = session.added.append
    session.commit = AsyncMock()
    return session


async def test_live_jobs_are_found_in_every_redis_structure(worker: Worker) -> None:
    jobs = [make_job() for _ in range(4)]
    await worker._redis.rpush("unit:intake", jobs[0].model_dump_json())
    await worker._redis.zadd("unit:intake:delayed", {jobs[1].model_dump_json(): 1.0})
    await worker._redis.rpush(worker._processing, jobs[2].model_dump_json())
    await worker._redis.rpush("unit:intake:dead", jobs[3].model_dump_json(), "not json")

    live = await recovery.documents_with_live_jobs(worker._redis, worker._settings)

    assert live == {str(job.document_id) for job in jobs}


async def test_recover_restages_only_documents_with_no_live_job(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    orphan, queued = _document(), _document(DocumentStatus.QUEUED)
    monkeypatch.setattr(recovery, "stuck_documents", AsyncMock(return_value=[orphan, queued]))
    live_job = make_job().model_copy(update={"document_id": queued.id})
    await worker._redis.rpush("unit:intake", live_job.model_dump_json())
    session = _session()

    report = await recovery.recover(
        session, worker._redis, worker._settings, older_than_seconds=900, apply=True
    )

    assert report.stuck == 2 and report.still_queued == 1
    assert report.orphans == [str(orphan.id)]
    staged = [row for row in session.added if isinstance(row, OutboxMessage)]
    assert [row.document_id for row in staged] == [orphan.id]
    session.commit.assert_awaited_once()


async def test_dry_run_lists_orphans_but_writes_nothing(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    orphan = _document()
    monkeypatch.setattr(recovery, "stuck_documents", AsyncMock(return_value=[orphan]))
    session = _session()

    report = await recovery.recover(
        session, worker._redis, worker._settings, older_than_seconds=900, apply=False
    )

    assert report.orphans == [str(orphan.id)] and report.applied is False
    assert session.added == []
    session.commit.assert_not_awaited()


# --- dead-letter triage --------------------------------------------------------


async def _park(worker: Worker, *jobs: object) -> None:
    await worker._redis.rpush(
        "unit:intake:dead",
        *[job if isinstance(job, str) else job.model_dump_json() for job in jobs],  # type: ignore[attr-defined]
    )


async def test_dead_letter_triage_drops_stale_replays_live_keeps_unreadable(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished = make_job(attempt=5)
    in_flight = make_job(attempt=5)
    deleted = make_job(attempt=5)
    await _park(worker, finished, in_flight, deleted, "not a job")
    statuses = {
        str(finished.document_id): DocumentStatus.VALIDATED,
        str(in_flight.document_id): DocumentStatus.EXTRACTING,
    }
    monkeypatch.setattr(recovery, "document_statuses", AsyncMock(return_value=statuses))

    report = await recovery.triage_dead_letters(
        _session(), worker._redis, worker._settings, apply=True
    )

    assert report.entries == 4 and report.unreadable == 1
    assert sorted(report.stale) == sorted([str(finished.document_id), str(deleted.document_id)])
    assert report.replayable == [str(in_flight.document_id)]
    assert await worker._redis.lrange("unit:intake:dead", 0, -1) == ["not a job"]
    queued = await worker._redis.lrange("unit:intake", 0, -1)
    assert len(queued) == 1
    replayed = IntakeJob.model_validate_json(queued[0])
    assert replayed.document_id == in_flight.document_id
    assert replayed.attempt == 1, "a replay gets a fresh retry budget"


async def test_dead_letter_dry_run_changes_nothing(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = make_job(attempt=5)
    await _park(worker, job)
    monkeypatch.setattr(recovery, "document_statuses", AsyncMock(return_value={}))

    report = await recovery.triage_dead_letters(
        _session(), worker._redis, worker._settings, apply=False
    )

    assert report.stale == [str(job.document_id)] and report.applied is False
    assert await worker._redis.llen("unit:intake:dead") == 1
    assert await worker._redis.llen("unit:intake") == 0


def test_in_flight_is_exactly_the_non_terminal_statuses() -> None:
    assert recovery.IN_FLIGHT == {
        DocumentStatus.RECEIVED,
        DocumentStatus.QUEUED,
        DocumentStatus.EXTRACTING,
        DocumentStatus.VALIDATING,
    }


def test_retry_default_rides_out_a_minute_long_vendor_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worker.main import _BACKOFF_SECONDS

    # The code default, not whatever .env or the shell says.
    monkeypatch.delenv("WORKER_MAX_RETRIES", raising=False)
    attempts = WorkerSettings(_env_file=None, metrics_enabled=False).worker_max_retries  # type: ignore[call-arg]
    waits = sum(_BACKOFF_SECONDS[: attempts - 1])  # waits between attempts, before jitter
    assert attempts == 5
    assert waits >= 60, f"retry window {waits}s is shorter than a one-minute outage"


# --- a worker that was cut off must not overwrite a finished document --------


def _stale_document(content: bytes) -> SimpleNamespace:
    import hashlib

    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id="acme-lending",
        correlation_id="unit-correlation-0001",
        document_type=DocumentType.LOAN,
        mime_type="application/pdf",
        storage_key="acme-lending/x.pdf",
        checksum_sha256=hashlib.sha256(content).hexdigest(),
        status=DocumentStatus.QUEUED,
        extracted_fields=[],
        validation_results=[],
    )


def _processor_session(document: SimpleNamespace, committed: list[DocumentStatus]) -> MagicMock:
    """A session whose locked re-reads return `committed`, one per refresh."""
    session = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = document
    session.execute = AsyncMock(return_value=result)
    session.commit = AsyncMock()
    session.flush = AsyncMock()
    statuses = iter(committed)

    async def refresh(
        instance: SimpleNamespace, *, attribute_names: tuple[str, ...], with_for_update: bool
    ) -> None:
        assert with_for_update, "every re-read before a status change must lock the row"
        assert "status" in attribute_names
        instance.status = next(statuses)

    session.refresh = AsyncMock(side_effect=refresh)
    return session


def _processor(content: bytes, *, ocr_error: Exception | None = None) -> Any:
    from worker.processor import DocumentProcessor

    storage = MagicMock()
    storage.get = AsyncMock(return_value=content)
    ocr = MagicMock()
    ocr.name = "mock"
    ocr.extract = AsyncMock(side_effect=ocr_error)
    return DocumentProcessor(storage=storage, ocr=ocr, rules=MagicMock())


def _audited(session: MagicMock) -> list[str]:
    return [str(call.args[0].action) for call in session.add.call_args_list]


async def test_a_document_finished_elsewhere_during_ocr_is_not_finished_again() -> None:
    content = b"%PDF-1.4 unit"
    document = _stale_document(content)
    # Claimed while still queued; by the time OCR returns another worker has
    # reaped the job and finished it.
    session = _processor_session(document, [DocumentStatus.QUEUED, DocumentStatus.VALIDATED])
    processor = _processor(content)

    outcome = await processor.process(session, make_job())

    assert outcome.status == DocumentStatus.VALIDATED
    processor._ocr.extract.assert_awaited_once()
    assert not any("VALIDATION_COMPLETED" in action for action in _audited(session))


async def test_a_document_finished_before_this_worker_claims_it_is_left_alone() -> None:
    content = b"%PDF-1.4 unit"
    document = _stale_document(content)
    # Loaded as QUEUED, but finished elsewhere before this worker's claim
    # reached the database (a cut-off worker's write arriving late).
    session = _processor_session(document, [DocumentStatus.VALIDATED])
    processor = _processor(content)

    outcome = await processor.process(session, make_job())

    assert outcome.status == DocumentStatus.VALIDATED
    processor._ocr.extract.assert_not_awaited()
    assert _audited(session) == []


async def test_a_stale_failure_does_not_overwrite_a_finished_document() -> None:
    from worker.ocr import OcrError

    content = b"%PDF-1.4 unit"
    document = _stale_document(content)
    session = _processor_session(document, [DocumentStatus.QUEUED, DocumentStatus.VALIDATED])
    processor = _processor(
        content, ocr_error=OcrError("unreadable", kind="unprocessable", permanent=True)
    )

    outcome = await processor.process(session, make_job())

    assert outcome.status == DocumentStatus.VALIDATED
    assert not any("PROCESSING_FAILED" in action for action in _audited(session))
