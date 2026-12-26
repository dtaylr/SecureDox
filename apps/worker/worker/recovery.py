"""Find documents stuck in a non-terminal status, and put them back in the pipeline.

The reliable queue (processing lists, heartbeats, reaping) means a job a worker
has taken is never lost. A document can still be stranded: its job was lost
before that queue existed, a bug ended a job without recording an outcome, or
someone flushed Redis. Then the row sits in EXTRACTING or QUEUED forever and
nothing retries it.

Three parts:

* `count_stuck` runs from the worker's maintenance loop and feeds the
  `securedox_documents_stuck` gauge, which the DocumentsStuck alert watches.
* `python -m worker.recovery --dead-letter` sorts the dead-letter queue:
  entries whose document has since finished (or no longer exists) are stale
  and dropped; entries whose document is still in flight are replayed with a
  fresh retry budget; anything that is not a readable job is left for a human.
  A dry run unless `--apply` is given.
* `python -m worker.recovery` is the operator's tool. It is a dry run unless
  `--apply` is given. A document whose job is still anywhere in Redis (queue,
  delayed retries, a processing list, dead-letter) is left alone, so recovery
  never creates a second live copy of a job. The rest are re-staged in the
  outbox, and the worker's relay publishes them. Processing is re-entrant: a
  document already in EXTRACTING restarts extraction.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.session import dispose_engine, get_sessionmaker
from app.models import Document
from app.services import outbox
from app.services.queue import build_job, connect_redis
from securedox_shared import DocumentStatus, IntakeJob
from worker.settings import WorkerSettings, get_worker_settings

logger = get_logger(__name__)

IN_FLIGHT: frozenset[DocumentStatus] = frozenset(
    status for status in DocumentStatus if not status.is_terminal
)


def _cutoff(older_than_seconds: int, now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)) - timedelta(seconds=older_than_seconds)


async def count_stuck(
    session: AsyncSession, *, older_than_seconds: int, now: datetime | None = None
) -> dict[str, int]:
    """Stuck documents per status. Every in-flight status is present, 0 when none."""
    rows = await session.execute(
        select(Document.status, func.count())
        .where(Document.status.in_(IN_FLIGHT))
        .where(Document.updated_at < _cutoff(older_than_seconds, now))
        .group_by(Document.status)
    )
    counts = {status.value: 0 for status in IN_FLIGHT}
    for status, count in rows.all():
        counts[DocumentStatus(status).value] = int(count)
    return counts


async def stuck_documents(
    session: AsyncSession, *, older_than_seconds: int, limit: int, now: datetime | None = None
) -> Sequence[Document]:
    result = await session.execute(
        select(Document)
        .where(Document.status.in_(IN_FLIGHT))
        .where(Document.updated_at < _cutoff(older_than_seconds, now))
        .order_by(Document.updated_at)
        .limit(limit)
    )
    return result.scalars().all()


def _document_ids(payloads: Iterable[str]) -> set[str]:
    ids: set[str] = set()
    for payload in payloads:
        try:
            ids.add(str(json.loads(payload)["document_id"]))
        except (ValueError, KeyError, TypeError):
            continue  # a poison message carries no usable id
    return ids


async def documents_with_live_jobs(redis: Redis, settings: WorkerSettings) -> set[str]:
    """Every document id that has a job anywhere in Redis right now."""
    payloads: list[str] = []
    payloads += await redis.lrange(settings.queue_name, 0, -1)  # type: ignore[misc]
    payloads += await redis.zrange(settings.delayed_queue, 0, -1)
    payloads += await redis.lrange(settings.dead_letter_queue, 0, -1)  # type: ignore[misc]
    for consumer_id in await redis.smembers(settings.consumers_key):  # type: ignore[misc]
        payloads += await redis.lrange(settings.processing_queue(consumer_id), 0, -1)  # type: ignore[misc]
    return _document_ids(payloads)


@dataclass(frozen=True)
class RecoveryReport:
    stuck: int
    #: Stuck, but a job for them is still in Redis: left alone.
    still_queued: int
    #: Stuck with no live job: re-staged when applied, listed in a dry run.
    orphans: list[str]
    applied: bool


async def recover(
    session: AsyncSession,
    redis: Redis,
    settings: WorkerSettings,
    *,
    older_than_seconds: int,
    limit: int = 500,
    apply: bool = False,
) -> RecoveryReport:
    """Re-stage stuck documents that have no live job. Commits only with apply=True."""
    stuck = await stuck_documents(session, older_than_seconds=older_than_seconds, limit=limit)
    live = await documents_with_live_jobs(redis, settings)
    orphans = [document for document in stuck if str(document.id) not in live]
    if apply:
        for document in orphans:
            job = build_job(
                document_id=document.id,
                tenant_id=document.tenant_id,
                document_type=document.document_type,
                storage_key=document.storage_key,
                mime_type=document.mime_type,
                checksum_sha256=document.checksum_sha256,
                correlation_id=document.correlation_id,
            )
            outbox.stage(session, job, queue_name=settings.queue_name)
            logger.warning(
                "stuck_document_restaged",
                document_id=str(document.id),
                status=document.status.value,
                stuck_since=document.updated_at.isoformat(),
            )
        await session.commit()
    return RecoveryReport(
        stuck=len(stuck),
        still_queued=len(stuck) - len(orphans),
        orphans=[str(document.id) for document in orphans],
        applied=apply,
    )


async def document_statuses(
    session: AsyncSession, document_ids: Iterable[str]
) -> dict[str, DocumentStatus]:
    """Current status of each document that still exists, by id."""
    ids = sorted(set(document_ids))
    if not ids:
        return {}
    rows = await session.execute(select(Document.id, Document.status).where(Document.id.in_(ids)))
    return {str(document_id): DocumentStatus(status) for document_id, status in rows.all()}


@dataclass(frozen=True)
class DeadLetterReport:
    entries: int
    #: The document finished after the job was parked, or no longer exists.
    stale: list[str]
    #: The document is still in flight: replayed with attempt 1 when applied.
    replayable: list[str]
    #: Not a readable job (a poison message): left in place for a human.
    unreadable: int
    applied: bool


async def triage_dead_letters(
    session: AsyncSession, redis: Redis, settings: WorkerSettings, *, apply: bool = False
) -> DeadLetterReport:
    """Drop stale dead-letter entries and replay live ones. Writes only with apply=True.

    Each entry is removed by its exact value (LREM), in one transaction with
    its replay, so an entry parked while this runs is never touched and a
    replayed job is never both parked and queued.
    """
    raws: list[str] = await redis.lrange(settings.dead_letter_queue, 0, -1)  # type: ignore[misc]
    jobs: list[tuple[str, IntakeJob]] = []
    unreadable = 0
    for raw in raws:
        try:
            jobs.append((raw, IntakeJob.model_validate_json(raw)))
        except ValueError:
            unreadable += 1
    statuses = await document_statuses(session, (str(job.document_id) for _, job in jobs))

    stale: list[tuple[str, IntakeJob]] = []
    replayable: list[tuple[str, IntakeJob]] = []
    for raw, job in jobs:
        status = statuses.get(str(job.document_id))
        (stale if status is None or status.is_terminal else replayable).append((raw, job))

    if apply and (stale or replayable):
        async with redis.pipeline(transaction=True) as pipe:
            for raw, _ in stale:
                pipe.lrem(settings.dead_letter_queue, 1, raw)
            for raw, job in replayable:
                pipe.lrem(settings.dead_letter_queue, 1, raw)
                pipe.rpush(
                    settings.queue_name, job.model_copy(update={"attempt": 1}).model_dump_json()
                )
            await pipe.execute()
        logger.warning(
            "dead_letters_triaged", dropped=len(stale), replayed=len(replayable), kept=unreadable
        )
    return DeadLetterReport(
        entries=len(raws),
        stale=[str(job.document_id) for _, job in stale],
        replayable=[str(job.document_id) for _, job in replayable],
        unreadable=unreadable,
        applied=apply,
    )


async def _main(argv: Sequence[str] | None = None) -> int:
    settings = get_worker_settings()
    parser = argparse.ArgumentParser(
        prog="python -m worker.recovery",
        description="Find documents stuck in a non-terminal status; re-stage them with --apply.",
    )
    parser.add_argument(
        "--older-than",
        type=int,
        default=settings.stuck_document_after_seconds,
        help="seconds without a status change (default: %(default)s)",
    )
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--apply", action="store_true", help="write; without it, report only")
    parser.add_argument(
        "--dead-letter",
        action="store_true",
        help="sort the dead-letter queue instead: drop stale entries, replay live ones",
    )
    args = parser.parse_args(argv)

    redis = connect_redis(str(settings.redis_url), socket_timeout=settings.redis_socket_timeout)
    if args.dead_letter:
        try:
            async with get_sessionmaker()() as session:
                dead = await triage_dead_letters(session, redis, settings, apply=args.apply)
        finally:
            await redis.aclose()
            await dispose_engine()
        drop, replay = ("dropped", "replayed") if dead.applied else ("would drop", "would replay")
        print(  # noqa: T201 - operator CLI output
            f"dead_letter={dead.entries} {drop}={len(dead.stale)} "
            f"{replay}={len(dead.replayable)} unreadable_kept={dead.unreadable}"
        )
        for document_id in dead.stale:
            print(f"  {drop} {document_id}")  # noqa: T201
        for document_id in dead.replayable:
            print(f"  {replay} {document_id}")  # noqa: T201
        return 0

    try:
        async with get_sessionmaker()() as session:
            report = await recover(
                session,
                redis,
                settings,
                older_than_seconds=args.older_than,
                limit=args.limit,
                apply=args.apply,
            )
    finally:
        await redis.aclose()
        await dispose_engine()

    verb = "restaged" if report.applied else "would restage"
    print(  # noqa: T201 - operator CLI output
        f"stuck={report.stuck} still_queued={report.still_queued} {verb}={len(report.orphans)}"
    )
    for document_id in report.orphans:
        print(f"  {verb} {document_id}")  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
