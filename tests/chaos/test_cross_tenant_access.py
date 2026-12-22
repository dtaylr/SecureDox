"""Scenario cross-tenant-access-denied (docs/sre-runbooks/security/idor-attempts-spike.md).

A northwind-health admin repeatedly requests an acme-lending document. Each
attempt must be a 404 (never 403, which would confirm the document exists),
must be counted as security_access_denied_total{reason="cross_tenant"} (which
the CrossTenantAccessAttempt alert reads), and must leave no audit event or
change behind. A request for an id no tenant owns is a plain 404 and is not
counted. Token-less requests must be counted as denials.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from tests.chaos import stack
from tests.helpers import user_factory
from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.db_client import audit_events_for_document
from tests.helpers.document_factory import document_fixture

ATTEMPTS = 3
DOCUMENT_ROUTE = "/api/v1/documents/{document_id}"
API_METRICS = f"{stack.API_URL}/metrics"


def _cross_tenant_count() -> float:
    return stack.metric(API_METRICS, "security_access_denied_total", reason="cross_tenant")


def _not_found_count() -> float:
    return stack.metric(
        API_METRICS, "http_requests_total", method="GET", route=DOCUMENT_ROUTE, status="404"
    )


def test_cross_tenant_reads_are_404_counted_and_leave_no_trace(acme: ApiClient) -> None:
    upload = acme.upload_document(document_fixture(unique_suffix=correlation_id("chaos-idor")))
    document_id = str(upload["id"])
    before: dict[str, Any] = stack.wait_for_status(acme, document_id)
    events_before = audit_events_for_document(document_id)

    northwind = ApiClient(base_url=acme.base_url)
    northwind.login(user_factory.test_user("admin", tenant_id="northwind-health"))
    not_found_before = _not_found_count()
    cross_tenant_before = _cross_tenant_count()

    for _ in range(ATTEMPTS):
        response = northwind.get_document_response(document_id)
        assert response.status_code == 404, response.text
        assert before["original_filename"] not in response.text

    assert _not_found_count() - not_found_before >= ATTEMPTS
    assert _cross_tenant_count() - cross_tenant_before == ATTEMPTS

    # Control: an id nobody owns is the same 404 to the caller, but no alarm.
    unknown = northwind.get_document_response(str(uuid.uuid4()))
    assert unknown.status_code == 404, unknown.text
    assert _cross_tenant_count() - cross_tenant_before == ATTEMPTS
    assert audit_events_for_document(document_id) == events_before
    # The whole detail, fields and rule outcomes included, is unchanged.
    assert acme.get_document(document_id) == before


def test_unauthenticated_reads_are_counted_as_denials(acme: ApiClient) -> None:
    denied_before = stack.metric(API_METRICS, "security_access_denied_total", reason="unauthorized")

    for _ in range(ATTEMPTS):
        response = httpx.get(f"{acme.base_url}/api/v1/documents", timeout=10)
        assert response.status_code == 401, response.text

    denied = stack.metric(API_METRICS, "security_access_denied_total", reason="unauthorized")
    assert denied - denied_before >= ATTEMPTS
