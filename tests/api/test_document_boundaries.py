from __future__ import annotations

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.document_factory import document_fixture
from tests.helpers.idempotency import assert_single_effect, fire_concurrently
from tests.helpers.user_factory import test_user
from tests.helpers.wait_for_job import wait_for_review_required


def test_post_documents_rejects_unauthenticated_user(api_client: ApiClient) -> None:
    response = api_client.unauthenticated_upload(
        document_fixture(unique_suffix=correlation_id("api-unauth"))
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


def test_post_documents_accepts_valid_upload(admin_api: ApiClient) -> None:
    fixture = document_fixture(unique_suffix=correlation_id("api-upload"))

    upload = admin_api.upload_document(fixture)

    assert upload["status"] == "QUEUED"
    assert upload["document_type"] == fixture.document_type
    assert upload["id"]


def test_get_document_enforces_ownership(admin_api: ApiClient) -> None:
    fixture = document_fixture(unique_suffix=correlation_id("api-idor"))
    upload = admin_api.upload_document(fixture)
    wait_for_review_required(admin_api, str(upload["id"]))

    northwind = ApiClient(base_url=admin_api.base_url)
    northwind.login(test_user("admin", tenant_id="northwind-health"))
    response = northwind.get_document_response(str(upload["id"]))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_patch_document_review_validates_payload(admin_api: ApiClient) -> None:
    fixture = document_fixture(unique_suffix=correlation_id("api-review-validation"))
    upload = admin_api.upload_document(fixture)
    document_id = str(upload["id"])
    wait_for_review_required(admin_api, document_id)

    response = admin_api.review_document_response(document_id, note="no")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_post_document_submit_prevents_duplicate_submit(admin_api: ApiClient) -> None:
    fixture = document_fixture(unique_suffix=correlation_id("api-duplicate-submit"))
    upload = admin_api.upload_document(fixture)
    document_id = str(upload["id"])
    wait_for_review_required(admin_api, document_id)

    first = admin_api.submit_document_response(document_id, note="first reviewer attestation")
    assert first.status_code == 200

    second = admin_api.submit_document_response(document_id, note="second reviewer attestation")
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "INVALID_STATE_TRANSITION"


@pytest.mark.parametrize("burst_number", range(4))
def test_the_same_submission_sent_at_once_is_recorded_once(
    admin_api: ApiClient, burst_number: int
) -> None:
    """A double-click. Copies used to find no earlier submission and all succeed.

    One burst could pass by luck, so there are several: before the fix, 9 of 12
    recorded the submission more than once.
    """
    fixture = document_fixture(unique_suffix=correlation_id(f"api-submit-burst-{burst_number}"))
    document_id = str(admin_api.upload_document(fixture)["id"])
    wait_for_review_required(admin_api, document_id)

    burst = fire_concurrently(8, lambda: admin_api.submit_document_response(document_id))

    assert_single_effect(
        burst,
        count_effects=lambda: len(
            admin_api.list_audit_logs(document_id=document_id, action="DOCUMENT_SUBMITTED")["items"]
        ),
        accepted={200},
        duplicate={409},
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"ts": "2026-01-01T00:00:00+00:00", "id": 5},
        {"ts": "2026-01-01T00:00:00", "id": "00000000-0000-4000-8000-000000000000"},
    ],
    ids=["number-id", "no-timezone"],
)
def test_a_crafted_page_cursor_is_refused(admin_api: ApiClient, payload: dict[str, Any]) -> None:
    cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()

    response = httpx.get(
        f"{admin_api.base_url}/api/v1/documents",
        params={"cursor": cursor},
        headers=admin_api._headers(),
        timeout=10,
    )

    assert response.status_code == 422


def test_get_audit_logs_returns_authorized_records_only(admin_api: ApiClient) -> None:
    fixture = document_fixture(unique_suffix=correlation_id("api-audit-scope"))
    upload = admin_api.upload_document(fixture)
    document_id = str(upload["id"])
    wait_for_review_required(admin_api, document_id)

    acme_logs = admin_api.list_audit_logs(document_id=document_id)
    assert acme_logs["items"]
    assert {event["document_id"] for event in acme_logs["items"]} == {document_id}

    northwind = ApiClient(base_url=admin_api.base_url)
    northwind.login(test_user("admin", tenant_id="northwind-health"))
    northwind_logs = northwind.list_audit_logs(document_id=document_id)
    assert northwind_logs["items"] == []


def test_audit_log_pages_join_up_without_gaps_or_repeats(admin_api: ApiClient) -> None:
    """Rows written in one transaction share a timestamp, so pages of one cross ties."""
    fixture = document_fixture(unique_suffix=correlation_id("api-audit-pages"))
    document_id = str(admin_api.upload_document(fixture)["id"])
    wait_for_review_required(admin_api, document_id)
    corrections = [
        {"field_name": name, "value": "Acme Holdings", "reason": "read from the scan"}
        for name in ("employer", "applicant_name", "employer")
    ]
    review = _patch(admin_api, document_id, "review", {"note": "ties", "corrections": corrections})
    assert review.status_code == 200
    everything = admin_api.list_audit_logs(document_id=document_id, limit=100)
    assert everything["meta"]["has_more"] is False
    timestamps = [event["created_at"] for event in everything["items"]]
    assert len(set(timestamps)) < len(timestamps)

    seen: list[str] = []
    cursor = None
    for _ in everything["items"]:
        page = admin_api.list_audit_logs(document_id=document_id, limit=1, cursor=cursor)
        seen += [event["id"] for event in page["items"]]
        cursor = page["meta"]["next_cursor"]
        assert page["meta"]["has_more"] is (cursor is not None)

    assert cursor is None
    assert seen == [event["id"] for event in everything["items"]]


def test_an_edit_racing_the_submission_never_lands_after_it(admin_api: ApiClient) -> None:
    fixture = document_fixture(unique_suffix=correlation_id("api-edit-race"))
    document_id = str(admin_api.upload_document(fixture)["id"])
    wait_for_review_required(admin_api, document_id)
    correction = {"field_name": "employer", "value": "Acme", "reason": "read from the scan"}

    def act(number: int) -> httpx.Response:
        if number == 4:
            return admin_api.submit_document_response(document_id)
        return _patch(admin_api, document_id, "fields", correction)

    with ThreadPoolExecutor(8) as pool:
        responses = list(pool.map(act, range(8)))

    assert responses[4].status_code == 200
    assert {response.status_code for response in responses} <= {200, 409}
    assert _patch(admin_api, document_id, "fields", correction).status_code == 409
    accepted = sum(response.status_code == 200 for response in responses) - 1
    events = admin_api.list_audit_logs(document_id=document_id, action="FIELD_CORRECTED")
    assert len(events["items"]) == accepted


def _patch(api: ApiClient, document_id: str, path: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.patch(
        f"{api.base_url}/api/v1/documents/{document_id}/{path}",
        json=body,
        headers=api._headers(),
        timeout=10,
    )
