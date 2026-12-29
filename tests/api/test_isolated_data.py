"""Tests do not share data: each one gets a tenant of its own (tests/conftest.py)."""

from __future__ import annotations

import httpx
import pytest

from tests.helpers.api_client import ApiClient
from tests.helpers.document_factory import document_fixture


def _document_ids(api: ApiClient) -> list[str]:
    response = httpx.get(
        f"{api.base_url}/api/v1/documents?limit=100",
        headers={"Authorization": f"Bearer {api.token}"},
        timeout=10,
    )
    response.raise_for_status()
    return [item["id"] for item in response.json()["items"]]


@pytest.mark.parametrize("run", ["first", "second"])
def test_identical_bytes_do_not_collide_between_tests(admin_api: ApiClient, run: str) -> None:
    """The same file every time. In a shared tenant the second upload is a 409,
    and so is the first when the suite runs again on the same stack."""
    assert _document_ids(admin_api) == []

    upload = admin_api.upload_document(document_fixture(unique_suffix="always-the-same-bytes"))

    assert _document_ids(admin_api) == [upload["id"]]
