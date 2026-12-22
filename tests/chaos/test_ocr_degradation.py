"""Scenario ocr-degradation-latency (docs/sre-runbooks/document-processing-latency.md).

The worker runs with OCR_DEGRADATION_RATE=1.0, so the mock adapter drops or
misreads every field, some of them at high confidence. Graceful degradation
means every document still finishes, none is accepted as VALIDATED on
corrupted data, and the signals the runbook names move.
"""

from __future__ import annotations

import time

import httpx

from tests.chaos import stack
from tests.helpers.api_client import ApiClient
from tests.helpers.document_factory import DocumentFixture

DOCUMENTS = 5


def _unlabelled_loan(index: int) -> DocumentFixture:
    # No SECUREDOX-FIXTURE block: the mock adapter synthesises the extraction,
    # which is the path the degradation rate applies to.
    content = f"%PDF-1.4\n% chaos degradation {index} {time.time_ns()}\n%%EOF\n".encode()
    return DocumentFixture(
        document_type="LOAN",
        filename=f"chaos-degraded-{index}.pdf",
        mime_type="application/pdf",
        content=content,
        fields={},
        confidences={},
    )


def test_ocr_degradation_sends_every_document_to_review(acme: ApiClient) -> None:
    with stack.service_env("worker", {"OCR_DEGRADATION_RATE": "1.0"}):
        uploads = [acme.upload_document(_unlabelled_loan(i)) for i in range(DOCUMENTS)]
        documents = [stack.wait_for_status(acme, str(u["id"])) for u in uploads]

        # The worker was recreated for this scenario, so its counters start at 0.
        processed = stack.metric(
            stack.WORKER_METRICS_URL, "document_processing_duration_seconds_count"
        )
        low_confidence = stack.metric(
            stack.WORKER_METRICS_URL, "ocr_confidence_score_bucket", le="0.5"
        )

    statuses = {str(d["id"]): d["status"] for d in documents}
    accepted = [doc_id for doc_id, status in statuses.items() if status == "VALIDATED"]
    assert not accepted, f"documents accepted on degraded OCR: {statuses}"
    assert processed >= DOCUMENTS, "document_processing_duration_seconds did not record the jobs"
    assert low_confidence > 0, "ocr_confidence_score recorded no low-confidence fields"

    # securedox_queue_depth is set by the API's readiness probe; the runbook
    # reads it to tell a slow worker from a slow OCR path.
    ready = httpx.get(f"{acme.base_url}/ready", timeout=5)
    assert ready.status_code == 200, ready.text
    depth = [
        value
        for name, labels, value in stack.scrape(f"{stack.API_URL}/metrics")
        if name == "securedox_queue_depth" and labels.get("queue") == "intake"
    ]
    assert depth, 'securedox_queue_depth{queue="intake"} is not exported'
