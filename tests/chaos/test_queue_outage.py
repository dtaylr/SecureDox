"""Scenario queue-outage-during-upload (docs/sre-runbooks/intake-queue-outage.md).

Redis is stopped while a document is uploaded. The transactional outbox must
keep the upload: the API answers 202 and stages the job in outbox_messages,
readiness reports the queue as down, and once Redis is back the worker's
outbox relay publishes the job and the document finishes.
"""

from __future__ import annotations

import httpx

from tests.chaos import stack
from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.db_client import db_connection
from tests.helpers.document_factory import document_fixture

#: RELAY_GRACE (30s) + outbox_relay_interval_seconds (10s), with headroom.
RELAY_DEADLINE_SECONDS = 90


def _outbox_published_at(document_id: str) -> list[object]:
    with db_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            "select published_at from outbox_messages where document_id = %s",
            (document_id,),
        )
        return [row["published_at"] for row in cursor.fetchall()]


def test_upload_during_queue_outage_is_relayed_after_recovery(acme: ApiClient) -> None:
    processed_before = stack.metric(stack.WORKER_METRICS_URL, "securedox_jobs_processed_total")

    with stack.service_stopped("redis"):
        ready = httpx.get(f"{acme.base_url}/ready", timeout=10)
        assert ready.status_code == 503, ready.text
        assert ready.json()["checks"]["queue"] == "error"

        upload = acme.upload_document(document_fixture(unique_suffix=correlation_id("chaos-q")))
        document_id = str(upload["id"])
        assert upload["status"] == "QUEUED"
        # Staged, not lost: one outbox row, not yet published.
        assert _outbox_published_at(document_id) == [None]

    document = stack.wait_for_status(acme, document_id, timeout_seconds=RELAY_DEADLINE_SECONDS)
    assert document["status"] in {"REVIEW_REQUIRED", "VALIDATED"}, document["status"]
    published = _outbox_published_at(document_id)
    assert len(published) == 1 and published[0] is not None, published
    assert stack.metric(stack.WORKER_METRICS_URL, "securedox_jobs_processed_total") > (
        processed_before
    )
    assert httpx.get(f"{acme.base_url}/ready", timeout=10).status_code == 200
