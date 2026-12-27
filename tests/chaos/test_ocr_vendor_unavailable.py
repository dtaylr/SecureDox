"""Scenario ocr-vendor-unavailable (docs/sre-runbooks/ocr-failure-spike.md).

The worker runs with OCR_PROVIDER=vendor and a vendor URL nothing listens on.
Every extraction is a transport error, which is retryable: the job must be
retried with backoff, then parked on the dead-letter queue (never dropped),
while uploads keep being accepted. After the vendor "recovers" (the worker is
restored), replaying the parked job must finish the document.
"""

from __future__ import annotations

import httpx

from tests.chaos import stack
from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.document_factory import document_fixture
from tests.helpers.retry import wait_until

#: Attempts 1..3 fail, then the job is dead-lettered. Pinned below the
#: production default (5, about 80 s of backoff) so the scenario stays short.
MAX_ATTEMPTS = 3
#: Port 9 (discard) on the worker's own loopback: connection refused at once.
UNREACHABLE_VENDOR = {
    "OCR_PROVIDER": "vendor",
    "OCR_VENDOR_URL": "http://127.0.0.1:9",
    "WORKER_MAX_RETRIES": str(MAX_ATTEMPTS),
}


def test_ocr_vendor_outage_dead_letters_then_replays(acme: ApiClient) -> None:
    with stack.service_env("worker", UNREACHABLE_VENDOR):
        upload = acme.upload_document(document_fixture(unique_suffix=correlation_id("chaos-ocr")))
        document_id = str(upload["id"])
        assert upload["status"] == "QUEUED"

        # Backoff is about 1 s then 4 s (+/-50% jitter), so the job is parked
        # within seconds.
        parked = wait_until(
            lambda: stack.dead_letter_entry(document_id),
            lambda entry: entry is not None,
            timeout_seconds=60,
            interval_seconds=1,
            description=f"dead-letter entry for {document_id}",
        )

        failures = stack.metric(
            stack.WORKER_METRICS_URL,
            "securedox_ocr_failures_total",
            provider="vendor",
            error="transport",
        )
        processing_failures = stack.metric(
            stack.WORKER_METRICS_URL, "document_processing_failures_total", reason="transport"
        )
        retries = stack.metric(
            stack.WORKER_METRICS_URL, "securedox_job_retries_total", reason="transport"
        )
        dead_lettered = stack.metric(
            stack.WORKER_METRICS_URL, "securedox_jobs_processed_total", outcome="dead_lettered"
        )
        stuck = acme.get_document(document_id)

        # The API never calls the OCR provider, so it stays ready throughout.
        ready = httpx.get(f"{acme.base_url}/ready", timeout=5)
        assert ready.status_code == 200, ready.text

    assert parked is not None
    assert failures >= MAX_ATTEMPTS, f"securedox_ocr_failures_total={failures}"
    assert processing_failures >= MAX_ATTEMPTS, f"failures_total={processing_failures}"
    assert dead_lettered >= 1
    # Attempts 1 and 2 were retried; attempt 3 was dead-lettered, not retried.
    assert retries == MAX_ATTEMPTS - 1, f"securedox_job_retries_total={retries}"
    assert stuck["status"] != "VALIDATED"

    # Recovery: the worker is back on the healthy adapter. Replaying the parked
    # job, as the runbook tells an operator to, finishes the document.
    stack.replay_dead_letter(parked)
    recovered = stack.wait_for_status(acme, document_id)
    assert recovered["status"] in {"REVIEW_REQUIRED", "VALIDATED"}, recovered["status"]
    assert stack.dead_letter_entry(document_id) is None
