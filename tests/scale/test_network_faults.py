"""Faults on the links between services, injected with Toxiproxy.

Containers rarely die cleanly in production. Links get slow, connections get
reset, one host loses its network while the others carry on. Each scenario
injects one such fault, checks the degradation stays inside a stated bound
while it lasts, removes it, and checks that nothing accepted was lost.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from statistics import median

import psycopg

from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.db_client import _database_url
from tests.helpers.document_factory import document_fixture
from tests.helpers.retry import wait_until
from tests.scale import topology
from tests.scale.test_two_consumers import completions_per_document, upload_many, wait_all_finished

#: Latency added to every Postgres response. An upload makes several round
#: trips, so it should slow down by a small multiple of this, not fail.
DB_LATENCY_MS = 200
#: Steady state: the median upload must stay under this with the latency in
#: place (warm connections measured about 3.4 s: roughly 17 round trips).
DB_LATENCY_MEDIAN_BOUND_MS = 5_000
#: Ceiling for any single upload. One that opens a new database connection
#: pays asyncpg's per-connection type introspection and statement parsing
#: (measured about 10.5 s at 200 ms), so p95 over 20 sequential uploads depends
#: on how many connections the pool happens to replace. A retry storm, a
#: timeout or pool starvation still lands above this.
DB_LATENCY_MAX_BOUND_MS = 15_000


def _timed_uploads(
    lb: ApiClient, count: int, label: str
) -> tuple[list[str], list[float], list[int]]:
    ids: list[str] = []
    latencies: list[float] = []
    statuses: list[int] = []
    for index in range(count):
        fixture = document_fixture(unique_suffix=correlation_id(f"{label}-{index}"))
        started = time.monotonic()
        response = lb.upload_document_response(fixture)
        latencies.append((time.monotonic() - started) * 1000)
        statuses.append(response.status_code)
        if response.status_code == 202:
            ids.append(str(response.json()["id"]))
    return ids, latencies, statuses


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]


def test_database_latency_slows_uploads_but_never_fails_them(lb: ApiClient) -> None:
    _, baseline, _ = _timed_uploads(lb, 10, "scale-db-base")
    with topology.toxic("postgres", "latency", latency=DB_LATENCY_MS, jitter=20):
        ids, slowed, statuses = _timed_uploads(lb, 20, "scale-db-slow")

    print(
        f"upload p95: baseline {_p95(baseline):.0f} ms, "
        f"with {DB_LATENCY_MS} ms DB latency {_p95(slowed):.0f} ms "
        f"(median {median(slowed):.0f} ms, max {max(slowed):.0f} ms)"
    )
    assert set(statuses) == {202}, f"statuses under DB latency: {statuses}"
    assert median(slowed) < DB_LATENCY_MEDIAN_BOUND_MS, f"median {median(slowed):.0f} ms"
    assert max(slowed) < DB_LATENCY_MAX_BOUND_MS, f"slowest upload {max(slowed):.0f} ms"
    wait_all_finished(ids)


def test_redis_connection_resets_lose_no_upload(lb: ApiClient) -> None:
    """Uploads keep succeeding (the outbox holds the jobs) and all finish later."""
    with topology.toxic("redis", "reset_peer", timeout=0):
        ids, _, statuses = _timed_uploads(lb, 10, "scale-redis-reset")
        unpublished = int(
            topology.psql("select count(*) from outbox_messages where published_at is null")
        )

    assert set(statuses) == {202}, f"statuses while Redis resets connections: {statuses}"
    assert unpublished >= 1, "jobs that could not be published must wait in the outbox"
    # The relay publishes rows older than 30 s every 10 s once Redis is back.
    wait_all_finished(ids, timeout=180)
    assert completions_per_document(ids) == {1: len(ids)}


def test_partitioned_worker_has_its_jobs_reaped_by_the_other(lb: ApiClient) -> None:
    """One worker loses its network mid-batch: the other takes over its jobs.

    When the partition heals, the cut-off worker comes back with jobs it
    believes it still owns. Nothing may finish twice.
    """
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as background:
        uploading = background.submit(upload_many, lb, 150, "scale-partition")
        busy = wait_until(
            topology.busy_consumer,
            lambda found: found is not None and found[1] >= 2,
            timeout_seconds=60,
            interval_seconds=0.1,
            description="a worker replica holding at least 2 jobs",
        )
        assert busy is not None
        hostname, _ = busy
        victim = next(c for c in topology.containers("worker") if c.startswith(hostname))
        with topology.partitioned(victim):
            document_ids = uploading.result(timeout=300)
            # Heartbeat TTL is 15 s; the survivor reaps, then finishes the batch.
            wait_all_finished(document_ids, timeout=180)
        # Healed: give the returning worker time to act on what it held.
        time.sleep(20)

    assert completions_per_document(document_ids) == {
        1: len(document_ids)
    }, "a healed partition must not finish a document twice"
    # The cut-off worker's row locks must not starve the survivor into the
    # dead-letter queue (Postgres ends its idle transaction, freeing them).
    dead = topology.redis_cli("LRANGE", "securedox:intake:dead", "0", "-1").splitlines()
    dead_here = {i for i in document_ids if any(i in entry for entry in dead)}
    assert not dead_here, f"dead-lettered during the partition: {sorted(dead_here)}"
    # The cut-off worker was reaped from the registry; it must have rejoined,
    # or a later crash of it would strand its jobs where no reaper looks.
    registered = topology.redis_cli("SMEMBERS", f"{topology.QUEUE_NAME}:consumers").split()
    assert len(registered) == 2, f"registered consumers after the heal: {registered}"
    assert len(topology.containers("worker")) == 2


def _lock_is_free(document_id: str) -> bool:
    with psycopg.connect(_database_url(), autocommit=True) as probe:
        try:
            with probe.transaction():
                probe.execute("set local lock_timeout = '200ms'")
                probe.execute("select 1 from documents where id = %s for update", (document_id,))
        except psycopg.errors.LockNotAvailable:
            return False
    return True


def _backend_state(pid: int) -> str | None:
    """pg_stat_activity state of one backend, or None once it is gone."""
    with psycopg.connect(_database_url(), autocommit=True) as probe:
        row = probe.execute("select state from pg_stat_activity where pid = %s", (pid,)).fetchone()
    return None if row is None else str(row[0])


def test_a_dead_consumers_stuck_session_is_ended_when_it_is_reaped() -> None:
    """A consumer that vanished mid-protocol must not keep its row locks.

    The session below locks a document, then sends a query with no Sync, as
    a worker cut off halfway through asyncpg's extended protocol would leave
    it. Postgres shows it "active", waiting for the client, so neither
    idle_in_transaction_session_timeout nor statement_timeout ends it, and
    behind a proxy that stays connected nothing else does. The consumer has
    no heartbeat: the next maintenance pass of a live worker reaps it and
    must end the session, which releases the lock.
    """
    consumer = f"scale-dead-{uuid.uuid4().hex[:8]}"
    holder = psycopg.connect(
        _database_url(),
        application_name=f"securedox-worker:{consumer}",
        options="-c idle_in_transaction_session_timeout=15000 -c statement_timeout=5000",
    )
    try:
        row = holder.execute(
            "select id from documents order by created_at desc limit 1 for update"
        ).fetchone()
        assert row is not None
        document_id = str(row[0])
        holder_pid = holder.info.backend_pid
        connection = holder.pgconn
        connection.enter_pipeline_mode()
        connection.send_query_params(b"select 1", None)
        connection.send_flush_request()
        while connection.flush() != 0:
            pass
        state = _backend_state(holder_pid)
        assert state == "active", f"setup: holder should be mid-protocol, was {state!r}"
        assert not _lock_is_free(document_id)

        topology.redis_cli("SADD", f"{topology.QUEUE_NAME}:consumers", consumer)
        wait_until(
            lambda: _lock_is_free(document_id),
            lambda free: free,
            timeout_seconds=20,
            interval_seconds=0.5,
            description="the reaper to end the dead consumer's session",
        )
        assert _backend_state(holder_pid) is None, "the dead consumer's session must be ended"
        consumers = topology.redis_cli("SMEMBERS", f"{topology.QUEUE_NAME}:consumers").split()
        assert consumer not in consumers
    finally:
        topology.redis_cli("SREM", f"{topology.QUEUE_NAME}:consumers", consumer)
        with contextlib.suppress(psycopg.Error):
            holder.close()
