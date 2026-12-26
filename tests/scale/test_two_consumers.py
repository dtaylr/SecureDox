"""Two worker replicas: kill one mid-job, and no document is lost or finished twice.

The reliable queue (per-consumer processing lists, heartbeats, reaping) was
proven with one worker restarting. With two, the surviving replica must reap
the dead one's jobs while it keeps working, which is the production case.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.document_factory import document_fixture
from tests.helpers.retry import wait_until
from tests.scale import topology

DOCUMENTS = 200
TERMINAL = ("VALIDATED", "REVIEW_REQUIRED", "REJECTED", "FAILED", "QUARANTINED")


def upload_many(lb: ApiClient, count: int, label: str) -> list[str]:
    def one(index: int) -> str:
        fixture = document_fixture(unique_suffix=correlation_id(f"{label}-{index}"))
        response = lb.upload_document_response(fixture)
        assert response.status_code == 202, response.text
        return str(response.json()["id"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(one, range(count)))


def unfinished(document_ids: list[str]) -> int:
    ids = ",".join(f"'{document_id}'" for document_id in document_ids)
    terminal = ",".join(f"'{status}'" for status in TERMINAL)
    return int(
        topology.psql(
            f"select count(*) from documents where id in ({ids}) and status not in ({terminal})"  # noqa: S608 - server-issued ids and digests, not user input
        )
    )


def completions_per_document(document_ids: list[str]) -> dict[int, int]:
    """How many documents finished validation 0, 1, 2... times (audit trail)."""
    ids = ",".join(f"'{document_id}'" for document_id in document_ids)
    rows = topology.psql(
        "select n, count(*) from ("  # noqa: S608 - server-issued ids and digests, not user input
        "  select d.id, count(a.id) as n from documents d"
        "  left join audit_events a on a.document_id = d.id"
        "   and a.action = 'VALIDATION_COMPLETED'"
        f" where d.id in ({ids}) group by d.id"
        ") per_document group by n order by n"
    )
    return {int(n): int(c) for n, c in (line.split("|") for line in rows.splitlines() if line)}


def wait_all_finished(document_ids: list[str], timeout: float = 180) -> None:
    wait_until(
        lambda: unfinished(document_ids),
        lambda remaining: remaining == 0,
        timeout_seconds=timeout,
        interval_seconds=2,
        description=f"all {len(document_ids)} documents to finish",
    )


def test_killing_one_worker_mid_job_loses_nothing_and_finishes_nothing_twice(
    lb: ApiClient,
) -> None:
    with ThreadPoolExecutor(max_workers=1) as background:
        uploading = background.submit(upload_many, lb, DOCUMENTS, "scale-kill")
        busy = wait_until(
            topology.busy_consumer,
            lambda found: found is not None,
            timeout_seconds=60,
            interval_seconds=0.1,
            description="a worker replica holding jobs",
        )
        assert busy is not None
        hostname, held = busy
        topology.docker("kill", hostname)
        document_ids = uploading.result(timeout=300)

    try:
        wait_all_finished(document_ids)
        survivors = topology.containers("worker")
        recovered = sum(
            topology.metric_on(container, 9100, "securedox_jobs_processed_total")
            for container in survivors
        )
    finally:
        topology.compose("up", "-d", "--no-deps", "--no-build", "--wait", "worker")

    assert held >= 1
    assert recovered >= 1
    assert completions_per_document(document_ids) == {
        1: DOCUMENTS
    }, "every document must finish validation exactly once"
    assert len(topology.containers("worker")) == 2
