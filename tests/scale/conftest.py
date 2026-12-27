"""Scale suite: the production-like topology (make up-scale, make test-scale).

Runs against infra/docker/docker-compose.scale.yml: 2 API replicas behind
nginx, 2 worker replicas, Toxiproxy in front of Postgres and Redis. The tests
kill, partition and slow single replicas, so they run only when
SECUREDOX_SCALE=1 (set by tests/scale/run-scale.sh). A broad `pytest tests`
run skips the directory and cannot take a developer's stack down.

test_edge.py is the exception: it checks nginx's production rate limit and
runs against the base stack (SECUREDOX_EDGE=1), before the scale profile is up.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.helpers import user_factory
from tests.helpers.api_client import ApiClient
from tests.scale import topology

_HERE = Path(__file__).parent


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    scale = os.getenv("SECUREDOX_SCALE") == "1"
    edge = os.getenv("SECUREDOX_EDGE") == "1"
    skip_scale = pytest.mark.skip(reason="needs the scale profile; set SECUREDOX_SCALE=1")
    skip_edge = pytest.mark.skip(reason="needs the base stack's nginx; set SECUREDOX_EDGE=1")
    for item in items:
        if _HERE not in item.path.parents:
            continue
        if item.path.name == "test_edge.py":
            if not edge:
                item.add_marker(skip_edge)
        elif not scale:
            item.add_marker(skip_scale)


@pytest.fixture
def lb() -> ApiClient:
    """A tenant admin talking to the API through nginx, as real clients do."""
    client = ApiClient(base_url=topology.LB_URL)
    client.login(user_factory.test_user("admin"))
    return client


@pytest.fixture(autouse=True)
def _no_toxics_left_behind() -> Iterator[None]:
    """Every scale test starts and ends with clean Toxiproxy links."""
    if os.getenv("SECUREDOX_SCALE") != "1":
        yield
        return
    topology.toxiproxy_reset()
    yield
    topology.toxiproxy_reset()
