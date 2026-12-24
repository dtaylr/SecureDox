"""nginx, the edge every real client goes through (base stack, SECUREDOX_EDGE=1).

Phase 0 (2026-12-23) found nginx crash-looping (cap_drop ALL on the stock
image), and its rate limit answering 503 with no Retry-After. No suite went
through nginx, so neither was noticed. These run against the production limits
(10 r/s per IP, burst 30; sign-in 5 r/min, burst 5), so run them before the
scale profile raises the limit.

The sign-in test uses up this host's sign-in allowance for about a minute.
"""

from __future__ import annotations

import httpx

from tests.scale import topology

API_BURST = 30


def test_nginx_is_up_and_proxies_health() -> None:
    response = httpx.get(f"{topology.LB_URL}/health", timeout=5)
    assert response.status_code == 200, response.text


def test_api_rate_limit_is_429_with_retry_after_after_the_burst() -> None:
    statuses: list[int] = []
    limited: httpx.Response | None = None
    with httpx.Client(base_url=topology.LB_URL, timeout=5) as client:
        for _ in range(API_BURST * 3):
            response = client.get("/api/v1/documents")  # unauthenticated: 401 until limited
            statuses.append(response.status_code)
            if response.status_code == 429:
                limited = response
                break

    assert limited is not None, f"no 429 after {len(statuses)} requests: {set(statuses)}"
    assert 503 not in statuses, "a rate-limited request must not look like an outage"
    assert statuses.index(429) >= API_BURST, f"limited before the burst: {statuses}"
    assert limited.headers["Retry-After"] == "1"
    assert limited.json()["error"]["code"] == "RATE_LIMITED"


def test_sign_in_rate_limit_is_429_with_a_longer_retry_after() -> None:
    body = {"username": "nobody", "password": "wrong", "tenant_id": "acme-lending"}
    limited: httpx.Response | None = None
    with httpx.Client(base_url=topology.LB_URL, timeout=5) as client:
        for _ in range(20):
            response = client.post("/api/v1/auth/login", json=body)
            if response.status_code == 429:
                limited = response
                break
            assert response.status_code == 401, response.text

    assert limited is not None, "sign-in was never rate limited"
    assert limited.headers["Retry-After"] == "60"
    assert limited.json()["error"]["code"] == "RATE_LIMITED"
