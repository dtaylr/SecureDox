"""The request transaction's after-commit hook and the outbox relay."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from app.db import session as session_module
from app.models import OutboxMessage
from app.services import outbox
from app.services.queue import InMemoryQueue, build_job
from securedox_shared import DocumentType


def _message() -> OutboxMessage:
    job = build_job(
        document_id=uuid.uuid4(),
        tenant_id="acme-lending",
        document_type=DocumentType.LOAN,
        storage_key="acme-lending/x.pdf",
        mime_type="application/pdf",
        checksum_sha256="a" * 64,
        correlation_id="unit-correlation-0001",
    )
    message = outbox.stage(MagicMock(), job, queue_name="securedox:intake")
    message.publish_attempts = 0
    return message


class _FakeSessionContext:
    def __init__(self, session: MagicMock) -> None:
        self._session = session

    async def __aenter__(self) -> MagicMock:
        return self._session

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def request_session(monkeypatch: pytest.MonkeyPatch, session: MagicMock) -> MagicMock:
    monkeypatch.setattr(
        session_module, "get_sessionmaker", lambda: lambda: _FakeSessionContext(session)
    )
    return session


async def test_callbacks_run_after_commit_in_order(request_session: MagicMock) -> None:
    calls: list[str] = []
    request_session.commit.side_effect = lambda: calls.append("commit")

    dependency = session_module.get_session()
    yielded = await anext(dependency)

    async def first() -> None:
        calls.append("first")

    async def second() -> None:
        calls.append("second")

    session_module.call_after_commit(yielded, first)
    session_module.call_after_commit(yielded, second)
    with pytest.raises(StopAsyncIteration):
        await anext(dependency)

    assert calls == ["commit", "first", "second"]


async def test_callbacks_are_dropped_when_the_request_fails(request_session: MagicMock) -> None:
    ran: list[str] = []

    dependency = session_module.get_session()
    yielded = await anext(dependency)

    async def publish() -> None:
        ran.append("publish")

    session_module.call_after_commit(yielded, publish)
    with pytest.raises(RuntimeError):
        await dependency.athrow(RuntimeError("handler failed"))

    request_session.rollback.assert_awaited_once()
    request_session.commit.assert_not_awaited()
    assert ran == []
    assert session_module._AFTER_COMMIT_KEY not in yielded.info


async def test_a_failing_callback_does_not_stop_the_next_one(session: MagicMock) -> None:
    ran: list[str] = []

    async def broken() -> None:
        raise ConnectionError("redis is down")

    async def healthy() -> None:
        ran.append("healthy")

    session_module.call_after_commit(session, broken)
    session_module.call_after_commit(session, healthy)

    await session_module.run_after_commit(session)

    assert ran == ["healthy"]


def _relay_session(session: MagicMock, messages: list[OutboxMessage]) -> MagicMock:
    rows = MagicMock()
    rows.scalars.return_value.all.return_value = messages
    session.execute = AsyncMock(return_value=rows)
    return session


async def test_relay_publishes_pending_messages_and_commits(session: MagicMock) -> None:
    messages = [_message(), _message()]
    queue = InMemoryQueue()

    sent = await outbox.publish_pending(_relay_session(session, messages), queue)

    assert sent == 2
    assert [job["document_id"] for job in queue.published] == [
        str(message.document_id) for message in messages
    ]
    assert all(message.publish_attempts == 1 for message in messages)
    session.commit.assert_awaited_once()


async def test_relay_stops_at_the_first_failure_and_keeps_the_rest_pending(
    session: MagicMock,
) -> None:
    messages = [_message(), _message(), _message()]

    class FlakyQueue(InMemoryQueue):
        async def enqueue(self, job: object) -> None:
            if self.published:
                raise ConnectionError("redis went away")
            await super().enqueue(job)  # type: ignore[arg-type]

    queue = FlakyQueue()
    sent = await outbox.publish_pending(_relay_session(session, messages), queue)

    assert sent == 1
    assert [message.publish_attempts for message in messages] == [1, 1, 0]
    session.commit.assert_awaited_once()  # the attempt counts are kept


async def test_relay_only_selects_messages_older_than_the_grace(session: MagicMock) -> None:
    relay = _relay_session(session, [])
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)

    await outbox.publish_pending(relay, InMemoryQueue(), now=now)

    statement = relay.execute.await_args.args[0]
    compiled = str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "published_at IS NULL" in compiled
    assert "2026-12-21 11:59:30" in compiled  # now minus the 30 s grace
    assert "FOR UPDATE SKIP LOCKED" in compiled


async def test_publish_one_skips_messages_already_sent(session: MagicMock) -> None:
    message = _message()
    message.published_at = datetime.now(UTC)
    session.get.return_value = message
    queue = InMemoryQueue()

    assert await outbox.publish_one(session, queue, message.id) is False
    assert queue.published == []
