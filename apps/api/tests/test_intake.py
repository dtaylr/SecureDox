"""The intake gate and the outbox hand-off.

The gate decides what untrusted bytes may enter the system. The hand-off
decides when the worker may learn about them: only after the document row has
committed, which is the race this repository used to lose.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.errors import (
    DuplicateDocumentError,
    PayloadTooLargeError,
    ServiceBusyError,
    UnsupportedMediaTypeError,
)
from app.db.session import run_after_commit
from app.models import Document, OutboxMessage
from app.services.intake import IntakeService, UploadRequest, sanitize_filename
from app.services.queue import InMemoryQueue
from app.services.storage import InMemoryStorage
from securedox_shared import DocumentStatus, DocumentType

PDF = b"%PDF-1.4\nunit test document\n"
PNG = b"\x89PNG\r\n\x1a\nrest"


def _request(content: bytes = PDF, mime: str = "application/pdf", **kw: str) -> UploadRequest:
    return UploadRequest(
        tenant_id=kw.get("tenant_id", "acme-lending"),
        document_type=DocumentType.LOAN,
        filename=kw.get("filename", "loan.pdf"),
        mime_type=mime,
        content=content,
        correlation_id="unit-correlation-0001",
        actor="admin",
    )


def _service(session: MagicMock, queue: InMemoryQueue | None = None) -> IntakeService:
    return IntakeService(
        session,
        storage=InMemoryStorage(),
        queue=queue or InMemoryQueue(),
        allowed_mime_types=["application/pdf", "image/png"],
        max_upload_bytes=1024,
        queue_name="securedox:intake",
    )


# --- filename sanitising ----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../etc/passwd", "passwd"),
        ("..\\..\\windows\\system.ini", "system.ini"),
        ("report\nInjected: log line.pdf", "reportInjected: log line.pdf".replace(":", "")),
        ('<script>"x"|?*.pdf', "scriptx.pdf"),
        ("   ", "unnamed"),
        ("", "unnamed"),
        ("a" * 400 + ".pdf", "a" * 255),
    ],
)
def test_sanitize_filename(raw: str, expected: str) -> None:
    assert sanitize_filename(raw) == expected


# --- the gate ---------------------------------------------------------------


async def test_oversized_upload_is_rejected_before_anything_is_stored(session: MagicMock) -> None:
    with pytest.raises(PayloadTooLargeError):
        await _service(session).accept(_request(content=b"%PDF-" + b"x" * 2048))
    assert session.added == []


async def test_empty_upload_is_rejected(session: MagicMock) -> None:
    with pytest.raises(UnsupportedMediaTypeError, match="empty"):
        await _service(session).accept(_request(content=b""))


async def test_mime_type_outside_the_allow_list_is_rejected(session: MagicMock) -> None:
    with pytest.raises(UnsupportedMediaTypeError, match="not an accepted"):
        await _service(session).accept(_request(mime="application/x-msdownload"))


@pytest.mark.parametrize(
    ("content", "mime"),
    [(PDF, "image/png"), (PNG, "application/pdf"), (b"MZ\x90\x00", "application/pdf")],
)
async def test_content_that_does_not_match_its_declared_type_is_rejected(
    session: MagicMock, content: bytes, mime: str
) -> None:
    with pytest.raises(UnsupportedMediaTypeError, match="do not match"):
        await _service(session).accept(_request(content=content, mime=mime))
    assert session.added == []


async def test_duplicate_upload_in_the_same_tenant_is_rejected(session: MagicMock) -> None:
    existing = MagicMock()
    existing.scalar_one_or_none.return_value = MagicMock(id="previous-id")
    session.execute.return_value = existing

    with pytest.raises(DuplicateDocumentError):
        await _service(session).accept(_request())


# --- the outbox hand-off ----------------------------------------------------


async def test_accepted_upload_stages_the_job_but_publishes_nothing_before_commit(
    session: MagicMock,
) -> None:
    queue = InMemoryQueue()

    outcome = await _service(session, queue).accept(_request())

    assert outcome.document.status is DocumentStatus.QUEUED
    assert queue.published == [], "a job must never reach Redis before the commit"
    staged = [row for row in session.added if isinstance(row, OutboxMessage)]
    assert len(staged) == 1
    payload = json.loads(staged[0].payload)
    assert payload["document_id"] == str(outcome.document.id)
    assert payload["tenant_id"] == "acme-lending"
    assert staged[0].queue_name == "securedox:intake"
    # The document, the outbox row and the audit rows share one transaction.
    assert any(isinstance(row, Document) for row in session.added)


async def test_job_is_published_once_the_transaction_commits(session: MagicMock) -> None:
    queue = InMemoryQueue()
    outcome = await _service(session, queue).accept(_request())
    staged = next(row for row in session.added if isinstance(row, OutboxMessage))
    session.get.return_value = staged

    await run_after_commit(session)

    assert [job["document_id"] for job in queue.published] == [str(outcome.document.id)]
    session.commit.assert_awaited()  # the published_at mark is committed


async def test_redis_down_after_commit_leaves_the_job_for_the_relay(session: MagicMock) -> None:
    class DownQueue(InMemoryQueue):
        async def enqueue(self, job: object) -> None:
            raise ConnectionError("redis is down")

    await _service(session, DownQueue()).accept(_request())
    staged = next(row for row in session.added if isinstance(row, OutboxMessage))
    session.get.return_value = staged

    # Must not raise: the upload committed, so the request has succeeded.
    await run_after_commit(session)

    assert staged.published_at is None


# --- load shedding ----------------------------------------------------------


class _DepthQueue(InMemoryQueue):
    """A queue whose reported depth is fixed by the test."""

    def __init__(self, depth: int) -> None:
        super().__init__()
        self._depth = depth

    async def depth(self) -> int:
        return self._depth


def _shedding_service(
    session: MagicMock, depth: int, *, limit: int = 100
) -> tuple[IntakeService, InMemoryStorage]:
    storage = InMemoryStorage()
    service = IntakeService(
        session,
        storage=storage,
        queue=_DepthQueue(depth),
        allowed_mime_types=["application/pdf"],
        max_upload_bytes=1024,
        max_backlog=limit,
        retry_after_seconds=17,
    )
    return service, storage


async def test_backlog_at_its_limit_sheds_with_retry_after_before_storing(
    session: MagicMock,
) -> None:
    service, storage = _shedding_service(session, depth=100)

    with pytest.raises(ServiceBusyError) as raised:
        await service.accept(_request())

    assert raised.value.http_status == 503
    assert raised.value.headers["Retry-After"] == "17"
    assert session.added == [], "a shed upload must not write a row"
    assert storage._objects == {}, "a shed upload must not store bytes"


async def test_backlog_under_its_limit_is_accepted(session: MagicMock) -> None:
    service, _ = _shedding_service(session, depth=99)

    outcome = await service.accept(_request())

    assert outcome.document.status is DocumentStatus.QUEUED


async def test_unreadable_backlog_does_not_shed(session: MagicMock) -> None:
    # depth() returns -1 when Redis cannot be read; the outbox covers that case.
    service, _ = _shedding_service(session, depth=-1, limit=1)

    outcome = await service.accept(_request())

    assert outcome.document.status is DocumentStatus.QUEUED


async def test_limit_zero_turns_shedding_off(session: MagicMock) -> None:
    service, _ = _shedding_service(session, depth=1_000_000, limit=0)

    outcome = await service.accept(_request())

    assert outcome.document.status is DocumentStatus.QUEUED


# --- racing duplicates ------------------------------------------------------


def _unique_violation(constraint: str) -> IntegrityError:
    return IntegrityError(
        "INSERT INTO documents ...",
        {},
        Exception(f'duplicate key value violates unique constraint "{constraint}"'),
    )


async def test_racing_duplicate_is_a_409_and_leaves_no_bytes_behind(session: MagicMock) -> None:
    storage = InMemoryStorage()
    service = IntakeService(
        session,
        storage=storage,
        queue=InMemoryQueue(),
        allowed_mime_types=["application/pdf"],
        max_upload_bytes=1024,
    )
    # Both requests passed the lookup; the constraint stops this one at flush.
    session.flush.side_effect = _unique_violation("uq_documents_tenant_checksum")

    with pytest.raises(DuplicateDocumentError):
        await service.accept(_request())

    session.rollback.assert_awaited()
    assert storage._objects == {}, "the losing upload's bytes must be deleted"


async def test_other_integrity_errors_are_not_reported_as_duplicates(session: MagicMock) -> None:
    session.flush.side_effect = _unique_violation("fk_documents_tenant")

    with pytest.raises(IntegrityError):
        await _service(session).accept(_request())


def test_service_busy_response_carries_retry_after() -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app()

    @app.get("/_unit/busy")
    async def _busy() -> None:
        raise ServiceBusyError(retry_after_seconds=9)

    response = TestClient(app).get("/_unit/busy")

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "9"
    assert response.json()["error"]["code"] == "SERVICE_BUSY"


@pytest.mark.parametrize("failure", ["statement_timeout", "pool_exhausted"])
def test_a_database_outage_is_503_with_retry_after_not_500(failure: str) -> None:
    from fastapi.testclient import TestClient
    from sqlalchemy.exc import OperationalError, TimeoutError

    from app.main import create_app

    app = create_app()

    @app.get("/_unit/db")
    async def _db() -> None:
        if failure == "statement_timeout":
            raise OperationalError(
                "SELECT ... WHERE checksum = 'secret-value'",
                {},
                Exception("canceling statement due to statement timeout"),
            )
        raise TimeoutError("QueuePool limit of size 10 overflow 5 reached")

    response = TestClient(app, raise_server_exceptions=False).get("/_unit/db")

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    body = response.json()["error"]
    assert body["code"] == "DATABASE_UNAVAILABLE"
    assert "secret-value" not in response.text, "SQL text must not reach the client"


def test_other_unexpected_errors_are_still_500() -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app()

    @app.get("/_unit/bug")
    async def _bug() -> None:
        raise RuntimeError("a real bug")

    response = TestClient(app, raise_server_exceptions=False).get("/_unit/bug")

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
