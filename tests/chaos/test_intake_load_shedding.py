"""Scenario intake-load-shedding (docs/sre-runbooks/intake-queue-outage.md).

Phase 0 (2026-12-23) measured the gap this closes: with the worker stopped,
601 of 601 uploads were accepted and the Redis list grew without bound.

Now the API refuses new work once the backlog reaches INTAKE_MAX_BACKLOG: 503,
code SERVICE_BUSY, a Retry-After header, nothing stored, and
securedox_intake_shed_total counts it. Every upload that was accepted still
finishes once the worker is back.
"""

from __future__ import annotations

from tests.chaos import stack
from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.document_factory import document_fixture

LIMIT = 5
ATTEMPTS = LIMIT + 4


def test_backlog_over_its_limit_is_shed_with_retry_after(acme: ApiClient) -> None:
    shed_before = stack.metric(f"{acme.base_url}/metrics", "securedox_intake_shed_total")
    accepted: list[str] = []
    refused: list[tuple[int, str | None, str]] = []

    with (
        stack.service_env("api", {"INTAKE_MAX_BACKLOG": str(LIMIT)}),
        stack.service_stopped("worker"),
    ):
        # Never clear the queue: that would strand real documents. Measure it.
        backlog_before = int(stack.redis_cli("LLEN", stack.QUEUE_NAME))
        assert backlog_before < LIMIT, f"backlog already {backlog_before}; drain it first"
        room = LIMIT - backlog_before
        documents_before = int(stack.psql("select count(*) from documents"))
        for index in range(ATTEMPTS):
            fixture = document_fixture(unique_suffix=correlation_id(f"chaos-shed-{index}"))
            response = acme.upload_document_response(fixture)
            if response.status_code == 202:
                accepted.append(str(response.json()["id"]))
            else:
                refused.append(
                    (
                        response.status_code,
                        response.headers.get("Retry-After"),
                        response.json()["error"]["code"],
                    )
                )
        documents_after = int(stack.psql("select count(*) from documents"))
        depth = int(stack.redis_cli("LLEN", stack.QUEUE_NAME))
        shed_after = stack.metric(f"{acme.base_url}/metrics", "securedox_intake_shed_total")

    assert len(accepted) == room, f"accepted {len(accepted)}, refused {refused}"
    assert refused == [(503, "30", "SERVICE_BUSY")] * (ATTEMPTS - room)
    assert depth == LIMIT, "the backlog must stop at its limit"
    assert documents_after - documents_before == room, "a shed upload must not write a row"
    assert shed_after - shed_before == ATTEMPTS - room

    # The worker is back: every accepted upload finishes; none was lost.
    for document_id in accepted:
        finished = stack.wait_for_status(acme, document_id, timeout_seconds=90)
        assert finished["status"] in {"REVIEW_REQUIRED", "VALIDATED"}, finished["status"]
