"""Scenario worker-crash-recovery (docs/sre-runbooks/intake-queue-outage.md).

The worker is SIGKILLed (no shutdown handler runs, as in an OOM kill).

* Jobs queued while it is down must wait in Redis and be processed once it
  is back.
* Jobs the worker had already taken must survive too: the one being
  extracted, and one waiting out a retry backoff. Until 326dc1d both were
  lost (BLPOP, and a retry held in an asyncio sleep): the document stayed
  EXTRACTING in neither queue. Now a taken job sits in the consumer's
  processing list, a retry in a Redis sorted set, and a dead consumer's jobs
  are requeued once its heartbeat expires (apps/worker/worker/main.py).
"""

from __future__ import annotations

import httpx

from tests.chaos import stack
from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.document_factory import document_fixture
from tests.helpers.retry import wait_until

QUEUED_WHILE_DOWN = 3
#: TEST-NET-1 (RFC 5737): never routed, so the vendor connect hangs until its
#: 5s connect timeout. That holds a job in flight long enough to kill it.
BLACKHOLE_VENDOR = {"OCR_PROVIDER": "vendor", "OCR_VENDOR_URL": "http://192.0.2.1"}
#: Upper bound only; the wait ends as soon as the document recovers. Backoff
#: has +/-50% jitter, so the 15 s wait after attempt 3 can be as short as
#: 7.5 s. If the restart outlasts it, attempt 4 fails too and waits 30-90 s
#: before the restarted worker takes it. 90 s plus restart and processing,
#: with headroom.
RECOVERY_SECONDS = 150


def test_jobs_queued_while_worker_is_down_are_processed_after_restart(acme: ApiClient) -> None:
    stack.kill("worker")
    try:
        uploads = [
            acme.upload_document(document_fixture(unique_suffix=correlation_id(f"chaos-w{i}")))
            for i in range(QUEUED_WHILE_DOWN)
        ]
        ids = [str(u["id"]) for u in uploads]
        assert {acme.get_document(i)["status"] for i in ids} == {"QUEUED"}
        queued = stack.redis_cli("LRANGE", stack.QUEUE_NAME, "0", "-1")
        assert all(i in queued for i in ids), "jobs were not waiting on the intake queue"
        # What on-call sees: the readiness probe publishes the backlog.
        assert httpx.get(f"{acme.base_url}/ready", timeout=10).status_code == 200
        depth = stack.metric(f"{stack.API_URL}/metrics", "securedox_queue_depth", queue="intake")
        assert depth >= QUEUED_WHILE_DOWN, f"securedox_queue_depth={depth}"
    finally:
        stack.start("worker")

    statuses = [stack.wait_for_status(acme, i)["status"] for i in ids]
    assert set(statuses) <= {"REVIEW_REQUIRED", "VALIDATED"}, statuses


def _assert_recovered(acme: ApiClient, document_id: str) -> None:
    """The document finishes; on timeout, report where its job is."""
    try:
        document = stack.wait_for_status(acme, document_id, timeout_seconds=RECOVERY_SECONDS)
    except AssertionError as exc:
        queued = document_id in stack.redis_cli("LRANGE", stack.QUEUE_NAME, "0", "-1")
        parked = stack.dead_letter_entry(document_id) is not None
        raise AssertionError(
            f"job not recovered: in intake queue={queued}, in dead-letter queue={parked}"
        ) from exc
    assert document["status"] in {"REVIEW_REQUIRED", "VALIDATED"}, document["status"]


def test_job_in_flight_survives_a_worker_kill(acme: ApiClient) -> None:
    stack.recreate("worker", BLACKHOLE_VENDOR)
    try:
        upload = acme.upload_document(document_fixture(unique_suffix=correlation_id("chaos-kill")))
        document_id = str(upload["id"])
        # EXTRACTING is committed just before the OCR call, which now hangs.
        wait_until(
            lambda: acme.get_document(document_id)["status"],
            lambda status: status == "EXTRACTING",
            timeout_seconds=15,
            interval_seconds=0.2,
            description=f"{document_id} to be extracting",
        )
        stack.kill("worker")
    finally:
        stack.recreate("worker")

    _assert_recovered(acme, document_id)


def test_job_waiting_on_retry_backoff_survives_a_worker_restart(acme: ApiClient) -> None:
    # Five attempts so attempt 3 is followed by a ~15 s backoff (7.5-22.5 s
    # with jitter), usually long enough to restart the worker inside it.
    overrides = {
        "OCR_PROVIDER": "vendor",
        "OCR_VENDOR_URL": "http://127.0.0.1:9",
        "WORKER_MAX_RETRIES": "5",
    }
    with stack.service_env("worker", overrides):
        upload = acme.upload_document(document_fixture(unique_suffix=correlation_id("chaos-bo")))
        document_id = str(upload["id"])
        wait_until(
            lambda: stack.metric(stack.WORKER_METRICS_URL, "securedox_ocr_failures_total"),
            lambda failures: failures >= 3,
            timeout_seconds=30,
            interval_seconds=0.5,
            description="the third failed attempt",
        )
    # Leaving the block restarted the worker inside the backoff window.

    _assert_recovered(acme, document_id)
