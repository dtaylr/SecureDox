"""Scenario stuck-document-recovery (docs/sre-runbooks/intake-queue-outage.md).

Phase 0 (2026-12-23) found 8 documents left in EXTRACTING for a day, with no
job anywhere in Redis, and nothing that noticed. This strands one the same
way (its job removed from Redis, its row aged past the threshold) and checks
that:

* the worker's securedox_documents_stuck gauge counts it;
* `python -m worker.recovery` lists it in a dry run and changes nothing;
* `--apply` re-stages it through the outbox, and it finishes.
"""

from __future__ import annotations

from tests.chaos import stack
from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.document_factory import document_fixture
from tests.helpers.retry import wait_until

SHORT_CHECKS = {"STUCK_CHECK_INTERVAL_SECONDS": "5", "STUCK_DOCUMENT_AFTER_SECONDS": "60"}


def _strand(acme: ApiClient) -> str:
    """Upload with the worker down, then lose the job and age the row."""
    with stack.service_stopped("worker"):
        upload = acme.upload_document(document_fixture(unique_suffix=correlation_id("chaos-stk")))
        document_id = str(upload["id"])
        entries = stack.redis_cli("LRANGE", stack.QUEUE_NAME, "0", "-1").splitlines()
        job = next(entry for entry in entries if document_id in entry)
        assert stack.redis_cli("LREM", stack.QUEUE_NAME, "1", job) == "1"
        stack.psql(
            "update documents set updated_at = now() - interval '1 hour' "  # noqa: S608 - server-issued ids and digests, not user input
            f"where id = '{document_id}'"
        )
    return document_id


def test_stranded_document_is_counted_then_recovered(acme: ApiClient) -> None:
    document_id = _strand(acme)

    with stack.service_env("worker", SHORT_CHECKS):
        wait_until(
            lambda: stack.metric(
                stack.WORKER_METRICS_URL, "securedox_documents_stuck", status="QUEUED"
            ),
            lambda stuck: stuck >= 1,
            timeout_seconds=30,
            interval_seconds=1,
            description="securedox_documents_stuck to count the stranded document",
        )

        dry_run = stack.worker_exec("python", "-m", "worker.recovery", "--older-than", "60")
        assert f"would restage {document_id}" in dry_run, dry_run
        assert acme.get_document(document_id)["status"] == "QUEUED", "a dry run changes nothing"

        applied = stack.worker_exec(
            "python", "-m", "worker.recovery", "--older-than", "60", "--apply"
        )
        assert f"restaged {document_id}" in applied, applied

        # The relay publishes outbox rows older than 30 s every 10 s.
        finished = stack.wait_for_status(acme, document_id, timeout_seconds=90)
        assert finished["status"] in {"REVIEW_REQUIRED", "VALIDATED"}, finished["status"]

        wait_until(
            lambda: stack.metric(
                stack.WORKER_METRICS_URL, "securedox_documents_stuck", status="QUEUED"
            ),
            lambda stuck: stuck == 0,
            timeout_seconds=30,
            interval_seconds=1,
            description="securedox_documents_stuck to return to 0",
        )


def test_recovery_leaves_a_document_with_a_live_job_alone(acme: ApiClient) -> None:
    """Old but still queued is a backlog, not a stranded document."""
    with stack.service_stopped("worker"):
        upload = acme.upload_document(document_fixture(unique_suffix=correlation_id("chaos-stq")))
        document_id = str(upload["id"])
        stack.psql(
            "update documents set updated_at = now() - interval '1 hour' "  # noqa: S608 - server-issued ids and digests, not user input
            f"where id = '{document_id}'"
        )
        outbox_before = stack.psql(
            f"select count(*) from outbox_messages where document_id = '{document_id}'"  # noqa: S608 - server-issued ids and digests, not user input
        )
        # The worker is stopped, so run the tool in a one-off worker container.
        report = stack.compose(
            "run",
            "--rm",
            "--no-deps",
            "worker",
            "python",
            "-m",
            "worker.recovery",
            "--older-than",
            "60",
            "--apply",
        ).stdout
        outbox_after = stack.psql(
            f"select count(*) from outbox_messages where document_id = '{document_id}'"  # noqa: S608 - server-issued ids and digests, not user input
        )

    assert document_id not in report, report
    assert outbox_after == outbox_before, "a document with a live job must not be re-staged"
    finished = stack.wait_for_status(acme, document_id, timeout_seconds=90)
    assert finished["status"] in {"REVIEW_REQUIRED", "VALIDATED"}
