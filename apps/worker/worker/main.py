"""Worker entrypoint: the consumer loop.

Delivery is at-least-once, so `DocumentProcessor` is written to be idempotent
and this loop is free to redeliver. The alternative — at-most-once — would mean
a crashed worker silently drops a regulated document, which is not a trade this
domain permits.

A job is never only in this process's memory:

* **Taken** with BLMOVE into this consumer's processing list, not BLPOP. It
  leaves that list only in the same Redis transaction that records what
  happened next (finished, scheduled for retry, or dead-lettered).
* **Retries** wait in a sorted set scored by due time, not in an asyncio
  sleep, and the maintenance loop moves them back onto the queue when due.
* **A dead consumer's jobs are recovered.** Each consumer refreshes a
  heartbeat key with a TTL; once it expires (SIGKILL, OOM, lost node), any
  other consumer moves the dead one's processing list back to the head of
  the queue. A crash does not count against the job's retry budget.

tests/chaos/test_worker_crash.py kills the worker mid-job and mid-backoff to
prove both survive.

Failure handling, in order of preference:

1. **Transient** (vendor timeout, redis blip) → requeue with an incremented
   attempt count and a backoff delay.
2. **Retries exhausted** → dead-letter queue, where an operator can inspect and
   replay. Never dropped.
3. **Unparseable message** → dead-letter immediately. A poison message that
   keeps being requeued starves the queue of real work.

Alongside the consumers run the **outbox relay**, which publishes intake jobs
the API committed but could not push to Redis (see `app.services.outbox`), and
the **maintenance loop** described above.

Shutdown drains: on SIGTERM the loop stops accepting new jobs and finishes the
one in flight, because a document killed mid-extraction has to be reprocessed
from the start. Anything still in the processing list afterwards goes back on
the queue before the consumer deregisters.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import signal
import socket
import time
import uuid
from typing import Any

import uvloop
from pydantic import ValidationError as PydanticValidationError
from redis.exceptions import WatchError
from sqlalchemy import text

from app.core.logging import (
    configure_logging,
    correlation_id_ctx,
    document_id_ctx,
    error_code_ctx,
    event_type_ctx,
    get_logger,
    job_id_ctx,
    latency_ms_ctx,
    status_ctx,
    tenant_id_ctx,
)
from app.db.session import dispose_engine, get_sessionmaker, set_application_name
from app.services import outbox
from app.services.queue import RedisQueue, connect_redis
from app.services.storage import build_storage
from securedox_observability import (
    configure_tracing,
    metrics,
)
from securedox_shared import IntakeJob
from worker.observability import serve_metrics
from worker.ocr import OcrError, build_adapter
from worker.processor import DocumentNotVisibleError, DocumentProcessor
from worker.recovery import count_stuck
from worker.rules import RuleRunner
from worker.settings import WorkerSettings, get_worker_settings

logger = get_logger(__name__)

#: Exponential backoff, capped. Index by attempt number.
_BACKOFF_SECONDS = (1, 4, 15, 60, 120)
#: Each wait is drawn uniformly from base x [1 - J, 1 + J]. Without jitter,
#: jobs that failed together (an OCR vendor outage) retry together, in waves
#: that hit the vendor at the moment it comes back. The mean wait is unchanged.
_JITTER = 0.5
#: Not for security: spreads retry times. SystemRandom keeps the linters quiet
#: without a suppression and costs nothing at this call rate.
_RNG = random.SystemRandom()


def backoff_delay(attempt: int, rng: random.Random = _RNG) -> float:
    """Seconds to wait before retrying after failed attempt `attempt` (1-based)."""
    base = _BACKOFF_SECONDS[min(attempt - 1, len(_BACKOFF_SECONDS) - 1)]
    return base * rng.uniform(1 - _JITTER, 1 + _JITTER)


class Worker:
    def __init__(self, settings: WorkerSettings) -> None:
        self._settings = settings
        # Any, as Redis.from_url returned before: redis-py's async methods are
        # typed as unions (`Awaitable[int] | int`) that mypy cannot narrow.
        self._redis: Any = connect_redis(
            str(settings.redis_url), socket_timeout=settings.redis_socket_timeout
        )
        self._processor = DocumentProcessor(
            storage=build_storage(settings.storage_backend, settings.storage_local_path),
            ocr=build_adapter(
                settings.ocr_provider,
                vendor_url=settings.ocr_vendor_url,
                vendor_api_key=settings.ocr_vendor_api_key,
                timeout_seconds=settings.ocr_timeout_seconds,
                degradation_rate=settings.ocr_degradation_rate,
            ),
            rules=RuleRunner(confidence_threshold=settings.ocr_confidence_threshold),
        )
        self._stopping = asyncio.Event()
        #: Unique per process start, so a restarted worker never adopts the
        #: processing list of the instance it replaced; it reaps it instead.
        self.consumer_id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        # Before the engine exists: every session of this process carries the
        # consumer id, so whoever reaps this consumer can end its sessions.
        set_application_name(settings.db_application_name(self.consumer_id))
        self._sessionmaker = get_sessionmaker()
        self._processing = settings.processing_queue(self.consumer_id)
        #: Monotonic time of the next stuck-document query; 0 runs it at once.
        self._next_stuck_check = 0.0

    def request_stop(self) -> None:
        """Signal handler: stop after the current job, do not interrupt it."""
        if not self._stopping.is_set():
            logger.info("shutdown_requested")
            self._stopping.set()

    async def run(self) -> None:
        """Consume until asked to stop, with `worker_concurrency` slots."""
        logger.info(
            "worker_started",
            queue=self._settings.queue_name,
            concurrency=self._settings.worker_concurrency,
            ocr_provider=self._settings.ocr_provider,
        )
        await self.register()
        consumers = [
            asyncio.create_task(self._consume(slot), name=f"consumer-{slot}")
            for slot in range(self._settings.worker_concurrency)
        ]
        consumers.append(asyncio.create_task(self._relay_outbox(), name="outbox-relay"))
        consumers.append(asyncio.create_task(self._maintain(), name="maintenance"))
        try:
            await asyncio.gather(*consumers)
        finally:
            with contextlib.suppress(Exception):
                await self.deregister()
            await self._redis.aclose()
            await dispose_engine()
            logger.info("worker_stopped")

    # --- consumer registry and recovery ------------------------------------

    async def register(self) -> None:
        """Announce this consumer and start its heartbeat."""
        await self._redis.sadd(self._settings.consumers_key, self.consumer_id)
        await self.heartbeat()

    async def heartbeat(self) -> None:
        """Refresh the heartbeat and re-assert membership of the registry.

        Re-adding matters after a partition: the other workers reap a consumer
        whose heartbeat lapsed and drop it from the registry. When this one
        reconnects it must rejoin, or a later crash would strand its jobs where
        no reaper looks.
        """
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.sadd(self._settings.consumers_key, self.consumer_id)
            pipe.set(
                self._settings.heartbeat_key(self.consumer_id),
                str(int(time.time())),
                ex=self._settings.consumer_heartbeat_ttl_seconds,
            )
            await pipe.execute()

    async def deregister(self) -> None:
        """Clean shutdown: requeue anything left in flight, then leave."""
        requeued = await self._requeue_all(self._processing)
        if requeued:
            logger.warning("in_flight_jobs_requeued_on_shutdown", count=requeued)
        await self._redis.delete(self._settings.heartbeat_key(self.consumer_id))
        await self._redis.srem(self._settings.consumers_key, self.consumer_id)

    async def reap_dead_consumers(self) -> int:
        """Put the jobs of consumers whose heartbeat expired back on the queue."""
        recovered = 0
        consumers = await self._redis.smembers(self._settings.consumers_key)
        for consumer_id in consumers:
            if consumer_id == self.consumer_id:
                continue
            if await self._redis.exists(self._settings.heartbeat_key(consumer_id)):
                continue
            # First, so the jobs we requeue are not blocked by its row locks.
            await self._end_db_sessions(consumer_id)
            moved = await self._requeue_all(self._settings.processing_queue(consumer_id))
            await self._redis.srem(self._settings.consumers_key, consumer_id)
            if moved:
                logger.warning("dead_consumer_jobs_recovered", consumer=consumer_id, count=moved)
            recovered += moved
        return recovered

    async def _end_db_sessions(self, consumer_id: str) -> int:
        """End a dead consumer's Postgres sessions, releasing its row locks.

        idle_in_transaction_session_timeout ends a session idle in a
        transaction, but not one the client left halfway through the extended
        protocol (messages sent, no Sync): that session stays "active" waiting
        for the client, and behind a proxy that is still connected it holds its
        locks until the proxy drops the connection (measured: still held after
        30 s; the partition scenario dead-lettered a document over it). Same
        database role, so no extra privilege is needed. Never raises: if the
        database is unreachable, the jobs are requeued anyway and the lock
        timeouts make their retries wait.
        """
        try:
            async with self._sessionmaker() as session:
                result = await session.execute(
                    text(
                        "select count(*) from ("
                        " select pg_terminate_backend(pid) as ended from pg_stat_activity"
                        " where application_name = :name and pid <> pg_backend_pid()"
                        ") terminated where ended"
                    ),
                    {"name": self._settings.db_application_name(consumer_id)},
                )
                ended = int(result.scalar_one())
                await session.commit()
        except Exception as exc:
            logger.warning(
                "dead_consumer_sessions_end_failed",
                consumer=consumer_id,
                error_type=type(exc).__name__,
            )
            return 0
        if ended:
            logger.warning("dead_consumer_sessions_ended", consumer=consumer_id, count=ended)
        return ended

    async def _requeue_all(self, processing: str) -> int:
        """Move every job in `processing` to the head of the intake queue."""
        moved = 0
        # LMOVE is atomic per job: a job is always in exactly one list, and
        # two consumers reaping the same list cannot both move one job.
        while await self._redis.lmove(processing, self._settings.queue_name, "RIGHT", "LEFT"):
            moved += 1
        return moved

    async def promote_due_retries(self, now: float | None = None, limit: int = 100) -> int:
        """Move retries whose backoff has elapsed from the delayed set to the queue."""
        delayed = self._settings.delayed_queue
        async with self._redis.pipeline(transaction=True) as pipe:
            while True:
                try:
                    # WATCH makes the read and the move one unit: if another
                    # consumer promotes first, EXEC aborts and we re-read,
                    # so a retry is never queued twice or dropped.
                    await pipe.watch(delayed)
                    due = await pipe.zrangebyscore(
                        delayed, "-inf", now if now is not None else time.time(), start=0, num=limit
                    )
                    if not due:
                        await pipe.reset()
                        return 0
                    pipe.multi()
                    pipe.zrem(delayed, *due)
                    pipe.rpush(self._settings.queue_name, *due)
                    await pipe.execute()
                    return len(due)
                except WatchError:
                    continue

    async def publish_queue_depths(self) -> dict[str, int]:
        """Set securedox_queue_depth for every part of the pipeline.

        The API only sets the intake depth, and only when /ready is called.
        The worker runs this every maintenance pass, so the gauge tracks the
        backlog whether or not anyone is probing the API, and it counts jobs
        waiting for a retry and jobs in progress, not only the main list.
        """
        settings = self._settings
        consumers = await self._redis.smembers(settings.consumers_key)
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.llen(settings.queue_name)
            pipe.zcard(settings.delayed_queue)
            pipe.llen(settings.dead_letter_queue)
            for consumer_id in consumers:
                pipe.llen(settings.processing_queue(consumer_id))
            intake, delayed, dead, *processing = await pipe.execute()
        depths = {
            "intake": int(intake),
            "delayed": int(delayed),
            "processing": sum(int(n) for n in processing),
            "dead": int(dead),
        }
        for queue, depth in depths.items():
            metrics.queue_depth.labels(queue=queue).set(depth)
        return depths

    async def publish_stuck_documents(self, now: float | None = None) -> dict[str, int] | None:
        """Set securedox_documents_stuck, at most once per stuck_check_interval."""
        clock = time.monotonic() if now is None else now
        if clock < self._next_stuck_check:
            return None
        self._next_stuck_check = clock + self._settings.stuck_check_interval_seconds
        async with self._sessionmaker() as session:
            counts = await count_stuck(
                session, older_than_seconds=self._settings.stuck_document_after_seconds
            )
        for status, count in counts.items():
            metrics.documents_stuck.labels(status=status).set(count)
        if any(counts.values()):
            logger.warning("documents_stuck", **counts)
        return counts

    async def maintain_once(self) -> None:
        """One maintenance pass. Never raises: Redis blips must not stop the worker."""
        try:
            await self.heartbeat()
            await self.promote_due_retries()
            await self.reap_dead_consumers()
            await self.publish_queue_depths()
        except Exception as exc:
            logger.warning("maintenance_failed", error_type=type(exc).__name__)
        try:
            await self.publish_stuck_documents()
        except Exception as exc:  # a database blip must not stop the worker either
            logger.warning("stuck_document_check_failed", error_type=type(exc).__name__)

    async def _maintain(self) -> None:
        while not self._stopping.is_set():
            await self.maintain_once()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stopping.wait(), timeout=self._settings.maintenance_interval_seconds
                )
        logger.debug("maintenance_exited")

    async def _consume(self, slot: int) -> None:
        while not self._stopping.is_set():
            raw = await self._take()
            if raw is None:
                continue

            job = await self._parse(raw)
            if job is None:
                continue

            token = correlation_id_ctx.set(job.correlation_id)
            tenant_token = tenant_id_ctx.set(job.tenant_id)
            document_token = document_id_ctx.set(str(job.document_id))
            job_token = job_id_ctx.set(f"{job.document_id}:{job.attempt}")
            event_token = event_type_ctx.set("document_job")
            status_token = status_ctx.set(None)
            latency_token = latency_ms_ctx.set(None)
            error_token = error_code_ctx.set(None)
            try:
                await self._handle(job, raw)
            finally:
                correlation_id_ctx.reset(token)
                tenant_id_ctx.reset(tenant_token)
                document_id_ctx.reset(document_token)
                job_id_ctx.reset(job_token)
                event_type_ctx.reset(event_token)
                status_ctx.reset(status_token)
                latency_ms_ctx.reset(latency_token)
                error_code_ctx.reset(error_token)
        logger.debug("consumer_exited", slot=slot)

    async def _relay_outbox(self) -> None:
        """Publish outbox messages the API left unpublished, until stopped."""
        queue = RedisQueue(self._redis, self._settings.queue_name)
        while not self._stopping.is_set():
            await self.relay_once(queue)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stopping.wait(), timeout=self._settings.outbox_relay_interval_seconds
                )
        logger.debug("outbox_relay_exited")

    async def relay_once(self, queue: RedisQueue) -> int:
        """One relay pass. Never raises: a database blip must not stop the worker."""
        try:
            async with self._sessionmaker() as session:
                return await outbox.publish_pending(session, queue)
        except Exception as exc:
            logger.warning("outbox_relay_failed", error_type=type(exc).__name__)
            return 0

    async def _take(self) -> str | None:
        """Move the next job into this consumer's processing list.

        Bounded timeout so shutdown stays responsive. The job stays in Redis
        (in the processing list) until `_finish` records its outcome.
        """
        try:
            result = await self._redis.blmove(
                self._settings.queue_name,
                self._processing,
                self._settings.poll_timeout_seconds,
                "LEFT",
                "RIGHT",
            )
        except Exception as exc:
            logger.warning("queue_unavailable", error_type=type(exc).__name__)
            await asyncio.sleep(2)
            return None
        return str(result) if result is not None else None

    async def _finish_reliably(
        self,
        raw: str | None,
        *,
        dead_letter: str | None = None,
        retry: tuple[str, float] | None = None,
    ) -> None:
        """`_finish`, retried until Redis accepts it or the worker stops.

        Giving up would leave the job in this live consumer's processing list,
        where no other consumer reaps it. If the worker stops first, the job
        is still in that list: `deregister` requeues it, or, if Redis is still
        unreachable, it is reaped once this consumer's heartbeat expires.
        """
        while True:
            try:
                await self._finish(raw, dead_letter=dead_letter, retry=retry)
                return
            except Exception as exc:
                logger.warning("job_release_failed", error_type=type(exc).__name__)
                if self._stopping.is_set():
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stopping.wait(), timeout=2)

    async def _finish(
        self,
        raw: str | None,
        *,
        dead_letter: str | None = None,
        retry: tuple[str, float] | None = None,
    ) -> None:
        """Release a taken job, recording its next step in the same transaction.

        `raw` is None when a job is handled without having been taken (tests,
        replays); then only the next step is written.
        """
        async with self._redis.pipeline(transaction=True) as pipe:
            if dead_letter is not None:
                pipe.rpush(self._settings.dead_letter_queue, dead_letter)
            if retry is not None:
                payload, due = retry
                pipe.zadd(self._settings.delayed_queue, {payload: due})
            if raw is not None:
                pipe.lrem(self._processing, 1, raw)
            await pipe.execute()

    async def _parse(self, raw: str) -> IntakeJob | None:
        try:
            return IntakeJob.model_validate_json(raw)
        except PydanticValidationError as exc:
            # Contract violation from the producer. Retrying cannot fix a
            # message that will never parse, so it goes straight to the DLQ.
            logger.error("poison_message", error_count=exc.error_count())
            await self._dead_letter(raw, reason="unparseable", taken=raw)
            return None

    async def _handle(self, job: IntakeJob, raw: str | None = None) -> None:
        try:
            async with self._sessionmaker() as session:
                outcome = await self._processor.process(session, job)
        except OcrError as exc:
            error_code_ctx.set(exc.kind)
            await self._retry(job, reason=exc.kind, taken=raw)
            return
        except DocumentNotVisibleError:
            # Backstop only: the API publishes after its commit (outbox), so
            # the row should already be visible. The first 1s backoff is
            # normally enough. Not an error, so no stack trace.
            error_code_ctx.set("document_not_visible")
            logger.info("document_not_yet_visible", document_id=str(job.document_id))
            await self._retry(job, reason="document_not_visible", taken=raw)
            return
        except Exception as exc:
            error_code_ctx.set(type(exc).__name__)
            logger.exception("job_failed", document_id=str(job.document_id))
            await self._retry(job, reason=type(exc).__name__, taken=raw)
            return

        # Outside the try: a Redis failure while releasing a finished job must
        # not be mistaken for a processing failure and retried.
        await self._finish_reliably(raw)
        logger.info(
            "job_complete",
            document_id=str(job.document_id),
            status=outcome.status.value,
            duration_seconds=round(outcome.duration_seconds, 3),
            latency_ms=round(outcome.duration_seconds * 1000, 3),
        )
        status_ctx.set(outcome.status.value)
        latency_ms_ctx.set(round(outcome.duration_seconds * 1000, 3))

    async def _retry(self, job: IntakeJob, *, reason: str, taken: str | None = None) -> None:
        """Requeue with backoff, or dead-letter once the budget is spent."""
        if job.attempt >= self._settings.worker_max_retries:
            logger.error(
                "retries_exhausted",
                document_id=str(job.document_id),
                attempts=job.attempt,
                reason=reason,
            )
            await self._dead_letter(job.model_dump_json(), reason=reason, taken=taken)
            metrics.jobs_processed_total.labels(outcome="dead_lettered").inc()
            return

        delay = backoff_delay(job.attempt)
        retried = job.model_copy(update={"attempt": job.attempt + 1})
        logger.warning(
            "job_retry_scheduled",
            document_id=str(job.document_id),
            attempt=retried.attempt,
            delay_seconds=round(delay, 3),
            reason=reason,
        )
        metrics.job_retries_total.labels(reason=reason).inc()

        # Scheduled in Redis, not in this process: the maintenance loop puts
        # it back on the queue when due, whichever consumer is alive then.
        await self._finish_reliably(taken, retry=(retried.model_dump_json(), time.time() + delay))

    async def _dead_letter(self, payload: str, *, reason: str, taken: str | None = None) -> None:
        """Park a message for operator inspection. Never silently dropped."""
        await self._finish_reliably(taken, dead_letter=payload)
        logger.error("dead_lettered", reason=reason)


async def _amain() -> None:
    settings = get_worker_settings()
    configure_logging(
        level=settings.log_level,
        fmt=settings.log_format,
        service=settings.service_name,
        version=settings.service_version,
    )
    configure_tracing(service_name=settings.service_name, service_version=settings.service_version)
    serve_metrics(settings.metrics_port, enabled=settings.metrics_enabled)

    worker = Worker(settings)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.request_stop)

    await worker.run()


def main() -> None:
    try:
        # The event loop uvicorn already gives the API. One worker process is
        # limited by one core, so a cheaper loop is directly more documents.
        uvloop.run(_amain())
    except KeyboardInterrupt:  # pragma: no cover - interactive use only
        pass


if __name__ == "__main__":
    main()
