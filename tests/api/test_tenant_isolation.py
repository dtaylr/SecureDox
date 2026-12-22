"""Cross-tenant access on every document route.

One acme-lending document, then a northwind-health admin tries each route
against it. Every attempt must look exactly like the document does not exist
(404, never 403, which would confirm it does), and none may change it.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.document_factory import document_fixture
from tests.helpers.user_factory import test_user
from tests.helpers.wait_for_job import wait_for_review_required


@pytest.fixture(scope="module")
def acme_document(api_client: ApiClient) -> dict[str, Any]:
    acme = ApiClient(base_url=api_client.base_url)
    acme.login(test_user("admin"))
    upload = acme.upload_document(document_fixture(unique_suffix=correlation_id("tenant-iso")))
    return wait_for_review_required(acme, str(upload["id"]))


@pytest.fixture(scope="module")
def northwind(api_client: ApiClient) -> ApiClient:
    client = ApiClient(base_url=api_client.base_url)
    client.login(test_user("admin", tenant_id="northwind-health"))
    return client


def _call(client: ApiClient, method: str, path: str, body: Any = None) -> httpx.Response:
    return httpx.request(
        method,
        f"{client.base_url}{path}",
        headers={"Authorization": f"Bearer {client.token}"},
        json=body,
        timeout=10,
    )


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("GET", "", None),
        ("GET", "/content", None),
        (
            "PATCH",
            "/fields",
            {"field_name": "applicant_name", "value": "Mallory", "reason": "cross-tenant"},
        ),
        ("PATCH", "/review", {"note": "cross-tenant review attempt", "corrections": []}),
        ("POST", "/submit", {"note": "cross-tenant submit attempt"}),
    ],
)
def test_other_tenant_gets_not_found_on_every_document_route(
    acme_document: dict[str, Any],
    northwind: ApiClient,
    method: str,
    suffix: str,
    body: Any,
) -> None:
    response = _call(northwind, method, f"/api/v1/documents/{acme_document['id']}{suffix}", body)

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_other_tenant_list_never_includes_the_document(
    acme_document: dict[str, Any], northwind: ApiClient
) -> None:
    response = _call(northwind, "GET", "/api/v1/documents?limit=100")

    assert response.status_code == 200
    assert acme_document["id"] not in {item["id"] for item in response.json()["items"]}


def test_cross_tenant_attempts_leave_the_document_unchanged(
    api_client: ApiClient, acme_document: dict[str, Any], northwind: ApiClient
) -> None:
    _call(northwind, "POST", f"/api/v1/documents/{acme_document['id']}/submit", {"note": "x" * 12})

    acme = ApiClient(base_url=api_client.base_url)
    acme.login(test_user("admin"))
    after = acme.get_document(str(acme_document["id"]))
    events = acme.list_audit_logs(document_id=str(acme_document["id"]))["items"]

    assert after["status"] == acme_document["status"]
    assert all(event["action"] != "DOCUMENT_SUBMITTED" for event in events)
