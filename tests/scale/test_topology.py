"""Two API replicas behind nginx: load is shared, and losing one is not an outage."""

from __future__ import annotations

import time

import httpx

from tests.helpers.api_client import ApiClient
from tests.scale import topology


def _requests_on(container: str) -> float:
    return topology.metric_on(container, 8000, "http_requests_total")


def test_scale_profile_runs_two_replicas_of_api_and_worker() -> None:
    assert len(topology.containers("api")) == 2
    assert len(topology.containers("worker")) == 2
    assert set(topology.toxiproxy_proxies()) == {"postgres", "redis"}


def test_load_balancer_spreads_requests_across_both_api_replicas(lb: ApiClient) -> None:
    replicas = topology.containers("api")
    before = {container: _requests_on(container) for container in replicas}
    with httpx.Client(base_url=lb.base_url, timeout=10) as client:
        for _ in range(40):
            response = client.get(
                "/api/v1/documents", headers={"Authorization": f"Bearer {lb.token}"}
            )
            assert response.status_code == 200, response.text

    served = {container: _requests_on(container) - before[container] for container in replicas}
    assert all(count >= 5 for count in served.values()), f"requests per replica: {served}"


def test_losing_an_api_replica_does_not_fail_reads(lb: ApiClient) -> None:
    victim = topology.containers("api")[0]
    topology.docker("kill", victim)
    statuses: list[int] = []
    slowest = 0.0
    try:
        with httpx.Client(base_url=lb.base_url, timeout=30) as client:
            for _ in range(30):
                started = time.monotonic()
                response = client.get(
                    "/api/v1/documents", headers={"Authorization": f"Bearer {lb.token}"}
                )
                slowest = max(slowest, time.monotonic() - started)
                statuses.append(response.status_code)
    finally:
        topology.compose("up", "-d", "--no-deps", "--no-build", "--wait", "api")

    # nginx retries an idempotent request on the surviving replica.
    assert set(statuses) == {200}, f"statuses while a replica was down: {statuses}"
    assert slowest < 10, f"slowest read while a replica was down: {slowest:.2f}s"
    assert len(topology.containers("api")) == 2
