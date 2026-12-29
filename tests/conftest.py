from __future__ import annotations

import pytest

from tests.helpers.api_client import ApiClient
from tests.helpers.tenant_factory import create_tenant
from tests.helpers.user_factory import test_user
from tests.testops import quarantine, sharding


def pytest_addoption(parser: pytest.Parser) -> None:
    sharding.add_option(parser)


def pytest_configure(config: pytest.Config) -> None:
    sharding.validate_option(config)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    quarantine.apply(config, items)
    sharding.select(config, items)


@pytest.fixture(scope="session")
def api_client() -> ApiClient:
    client = ApiClient()
    if not client.health():
        pytest.skip("SecureDox API is not running; start the local stack with make up.")
    return client


@pytest.fixture
def isolated_tenant(api_client: ApiClient, request: pytest.FixtureRequest) -> str:
    """A new, empty tenant that only this test uses."""
    return create_tenant(request.node.name)


@pytest.fixture
def admin_api(api_client: ApiClient, isolated_tenant: str) -> ApiClient:
    """An admin of this test's own tenant, on a client no other test holds."""
    client = ApiClient(base_url=api_client.base_url)
    client.login(test_user("admin", tenant_id=isolated_tenant))
    return client
