"""Fault-injection scenarios (P2 area `extended_chaos`).

Each test injects one fault from tests/observability/failure-injection-scenarios.json
and checks that the system degrades the way the linked runbook says, and that
the signals the runbook relies on actually move.

These tests stop, kill and recreate services of the local docker compose stack.
They run only when SECUREDOX_CHAOS=1, which `make test-chaos`
(tests/chaos/run-scenarios.sh) sets. Otherwise the whole directory is skipped,
so a broad `pytest tests` run can never take a developer's stack down.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from tests.chaos.stack import ROOT
from tests.helpers import user_factory
from tests.helpers.api_client import ApiClient

_OPT_IN = "SECUREDOX_CHAOS"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.getenv(_OPT_IN) == "1":
        return
    skip = pytest.mark.skip(
        reason=f"chaos scenarios restart stack services; set {_OPT_IN}=1 or run make test-chaos"
    )
    here = Path(__file__).parent
    for item in items:
        if here in item.path.parents:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def docker_stack(api_client: ApiClient) -> ApiClient:
    """The running stack, with docker available to inject faults into it."""
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed; chaos scenarios need the compose stack.")
    return api_client


@pytest.fixture
def acme(docker_stack: ApiClient) -> ApiClient:
    client = ApiClient(base_url=docker_stack.base_url)
    client.login(user_factory.test_user("admin"))
    return client


@pytest.fixture
def empty_checkout(tmp_path: Path) -> Path:
    """A working directory with the release policies and no evidence at all."""
    (tmp_path / "security" / "policies").mkdir(parents=True)
    for name in ("risk-model.yml", "waivers.yml"):
        shutil.copy(ROOT / "security/policies" / name, tmp_path / "security/policies" / name)
    (tmp_path / "reports").mkdir()
    return tmp_path
