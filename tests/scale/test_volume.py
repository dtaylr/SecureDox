"""The hot queries at production volume (make seed-volume: 200,000 documents).

An empty database lets every query look fast. These run EXPLAIN ANALYZE on
the queries the API and worker run most, against the seeded volume, and
check that each uses the index meant for it and stays fast for the largest
and the smallest tenant alike.

Found on 2026-12-23: the documents list for a small tenant read 21,628 rows to
return 26 (19-20 ms), and the cost grew with the whole table. Migration 0005
added ix_documents_tenant_created_id; the page now reads 26 rows in ~2 ms.
"""

from __future__ import annotations

import json

import pytest

from tests.scale import topology

MIN_SEEDED = 100_000
#: Generous for a 2-CPU Docker VM; the measured values are 1-3 ms.
FAST_MS = 25.0


def _plan(sql: str) -> dict[str, object]:
    raw = topology.psql(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}")
    return dict(json.loads(raw)[0])


def _nodes(node: dict[str, object]) -> list[dict[str, object]]:
    found = [node]
    for child in node.get("Plans", []) or []:  # type: ignore[union-attr]
        found += _nodes(child)  # type: ignore[arg-type]
    return found


def _check(sql: str, index: str) -> float:
    plan = _plan(sql)
    nodes = _nodes(plan["Plan"])  # type: ignore[arg-type]
    seq_scans = [
        n for n in nodes if n["Node Type"] == "Seq Scan" and n.get("Relation Name") == "documents"
    ]
    used = {n.get("Index Name") for n in nodes}
    discarded = sum(int(n.get("Rows Removed by Filter", 0) or 0) for n in nodes)  # type: ignore[call-overload]
    elapsed = float(plan["Execution Time"])  # type: ignore[arg-type]
    print(f"{index}: {elapsed:.2f} ms, rows discarded {discarded}")
    assert not seq_scans, f"sequential scan on documents: {sql}"
    assert index in used, f"expected {index}, plan used {used}"
    assert discarded < 1_000, f"read {discarded} rows only to throw them away"
    assert elapsed < FAST_MS, f"{elapsed:.2f} ms"
    return elapsed


@pytest.fixture(scope="module")
def tenants() -> tuple[str, str]:
    seeded = int(
        topology.psql("select count(*) from documents where tenant_id like 'vol-tenant-%'")
    )
    # Fail closed: without the volume these checks would pass on nothing.
    assert seeded >= MIN_SEEDED, f"only {seeded} volume documents; run make seed-volume first"
    topology.psql("ANALYZE documents")
    rows = topology.psql(
        "select tenant_id from documents where tenant_id like 'vol-tenant-%' "
        "group by tenant_id order by count(*) desc"
    ).split()
    return rows[0], rows[-1]


@pytest.mark.parametrize("which", ["largest", "smallest"])
def test_documents_list_reads_only_the_page(tenants: tuple[str, str], which: str) -> None:
    tenant = tenants[0] if which == "largest" else tenants[1]
    _check(
        f"select * from documents where tenant_id = '{tenant}' "  # noqa: S608 - server-issued ids and digests, not user input
        "order by created_at desc, id desc limit 26",
        "ix_documents_tenant_created_id",
    )


def test_documents_list_filtered_by_status_uses_the_status_index(tenants: tuple[str, str]) -> None:
    _check(
        f"select * from documents where tenant_id = '{tenants[0]}' and status = 'REVIEW_REQUIRED' "  # noqa: S608 - server-issued ids and digests, not user input
        "order by created_at desc, id desc limit 26",
        "ix_documents_tenant_status_created",
    )


def test_duplicate_lookup_uses_the_unique_index(tenants: tuple[str, str]) -> None:
    checksum = topology.psql(
        f"select checksum_sha256 from documents where tenant_id = '{tenants[0]}' limit 1"  # noqa: S608 - server-issued ids and digests, not user input
    )
    _check(
        f"select * from documents where tenant_id = '{tenants[0]}' "  # noqa: S608 - server-issued ids and digests, not user input
        f"and checksum_sha256 = '{checksum}'",
        "uq_documents_tenant_checksum",
    )


def test_stuck_document_check_reads_only_in_flight_rows(tenants: tuple[str, str]) -> None:
    _check(
        "select status, count(*) from documents "
        "where status in ('RECEIVED', 'QUEUED', 'EXTRACTING', 'VALIDATING') "
        "and updated_at < now() - interval '15 minutes' group by status",
        "ix_documents_in_flight_updated",
    )
