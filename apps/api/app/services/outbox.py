"""Staging and publishing intake jobs through the transactional outbox.

See `app.models.outbox` for why the outbox exists. This module has the three
operations on it:

* `stage`: called inside the request transaction, next to the document insert.
* `publish_one`: called by the API right after that transaction commits.
* `publish_pending`: called by the worker's relay for anything left behind.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models import OutboxMessage
from app.services.queue import JobQueue
from securedox_observability import metrics
from securedox_shared import IntakeJob

logger = get_logger(__name__)

#: How long the relay leaves a fresh message alone. The API publishes within
#: milliseconds of its commit; the grace keeps the relay from racing it and
#: sending the same job twice in the normal case.
RELAY_GRACE = timedelta(seconds=30)


def stage(session: AsyncSession, job: IntakeJob, *, queue_name: str) -> OutboxMessage:
    """Add the job to the outbox in the caller's transaction."""
    message = OutboxMessage(
        id=uuid.uuid4(),
        tenant_id=job.tenant_id,
        document_id=job.document_id,
        queue_name=queue_name,
        payload=job.model_dump_json(),
    )
    session.add(message)
    return message


async def publish_one(session: AsyncSession, queue: JobQueue, message_id: uuid.UUID) -> bool:
    """Publish one staged message and mark it sent. True when it went out.

    Runs after the staging transaction committed, so the worker can never see
    a job for a row that is not visible yet. If Redis is down the message stays
    pending and the relay sends it later; the upload itself has succeeded.
    """
    message = await session.get(OutboxMessage, message_id)
    if message is None or message.published_at is not None:
        return False
    await queue.enqueue(IntakeJob.model_validate_json(message.payload))
    await _mark_published(session, [message.id])
    await session.commit()
    return True


async def publish_pending(
    session: AsyncSession,
    queue: JobQueue,
    *,
    older_than: timedelta = RELAY_GRACE,
    limit: int = 100,
    now: datetime | None = None,
) -> int:
    """Publish unpublished messages older than `older_than`; return how many.

    `FOR UPDATE SKIP LOCKED` lets several relays run without sending the same
    message twice. A message that fails to publish keeps its lock until this
    transaction ends, counts the attempt, and is tried again on the next pass.
    """
    cutoff = (now or datetime.now(UTC)) - older_than
    stmt = (
        select(OutboxMessage)
        .where(OutboxMessage.published_at.is_(None), OutboxMessage.created_at < cutoff)
        .order_by(OutboxMessage.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    messages = list((await session.execute(stmt)).scalars().all())

    published: list[uuid.UUID] = []
    for message in messages:
        message.publish_attempts += 1
        try:
            await queue.enqueue(IntakeJob.model_validate_json(message.payload))
        except Exception as exc:
            logger.warning(
                "outbox_publish_failed",
                document_id=str(message.document_id),
                attempts=message.publish_attempts,
                error_type=type(exc).__name__,
            )
            # Redis is most likely down: stop here instead of failing the
            # rest of the batch one by one.
            break
        published.append(message.id)

    if published:
        await _mark_published(session, published)
        metrics.job_retries_total.labels(reason="outbox_relay").inc(len(published))
        logger.info("outbox_relayed", count=len(published))
    await session.commit()
    return len(published)


async def _mark_published(session: AsyncSession, ids: list[uuid.UUID]) -> None:
    # The database clock, like created_at: the API and the worker run in
    # separate containers whose clocks can disagree.
    await session.execute(
        update(OutboxMessage)
        .where(OutboxMessage.id.in_(ids))
        .values(published_at=func.now())
        .execution_options(synchronize_session=False)
    )
