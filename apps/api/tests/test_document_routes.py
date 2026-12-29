"""The document routes, over HTTP, with the database replaced by a double.

Tenant isolation and the SQL are proven on the real stack (tests/api, tests/db).
These prove what the handlers decide: who may call, what a correction records,
what a second submission gets, and what a hostile cursor or filename can do.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.core.security import issue_token
from app.db.session import get_session
from app.main import create_app
from app.models import AuditEvent, Document, ExtractedField
from app.services.storage import InMemoryStorage
from securedox_shared import AuditAction, DocumentStatus, DocumentType, FieldSource

CONTENT = b"%PDF- original bytes"


def _document(status: DocumentStatus = DocumentStatus.REVIEW_REQUIRED) -> Document:
    document = Document(
        id=uuid.uuid4(),
        tenant_id="acme-lending",
        document_type=DocumentType.LOAN,
        status=status,
        original_filename="loan.pdf",
        mime_type="application/pdf",
        size_bytes=len(CONTENT),
        checksum_sha256="0" * 64,
        storage_key="acme-lending/loan.pdf",
        correlation_id="unit-correlation-0001",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    document.extracted_fields = [
        ExtractedField(
            field_name=name,
            value=value,
            confidence=0.9,
            source=FieldSource.OCR,
            is_pii=name == "ssn",
        )
        for name, value in (("ssn", "000-12-3456"), ("employer", None), ("loan_amount", "$50.00"))
    ]
    return document


class Api:
    def __init__(self, session: MagicMock) -> None:
        self.session = session
        self.document = _document()
        self.submitted_before = False
        session.refresh = AsyncMock()
        session.execute = AsyncMock(side_effect=self._execute)

        async def flush() -> None:
            for row in session.added:
                row.id = row.id or uuid.uuid4()

        session.flush = flush
        app = create_app()
        app.state.storage = InMemoryStorage()
        app.state.storage._objects[self.document.storage_key] = CONTENT

        async def override() -> AsyncIterator[MagicMock]:
            yield session

        app.dependency_overrides[get_session] = override
        self.client = TestClient(app, raise_server_exceptions=False)

    async def _execute(self, statement: Any) -> MagicMock:
        found: object = self.document
        if "audit_events" in str(statement):
            found = uuid.uuid4() if self.submitted_before else None
        rows = MagicMock()
        rows.scalar_one_or_none.return_value = found
        rows.scalars.return_value.all.return_value = [self.document]
        return rows

    def call(
        self,
        method: str,
        path: str = "",
        role: str = "reviewer",
        resource: str = "documents",
        **kwargs: Any,
    ) -> Any:
        token = issue_token(subject=role, tenant_id="acme-lending", roles={role})
        return self.client.request(
            method,
            f"/api/v1/{resource}{path}",
            headers={"Authorization": f"Bearer {token}"},
            **kwargs,
        )

    def correct(self, field: str, value: str) -> Any:
        body = {"field_name": field, "value": value, "reason": "read from the scan"}
        return self.call("PATCH", f"/{self.document.id}/fields", json=body)

    @property
    def events(self) -> list[AuditEvent]:
        return [row for row in self.session.added if isinstance(row, AuditEvent)]


@pytest.fixture
def api(session: MagicMock) -> Api:
    return Api(session)


def _field(api: Api, name: str) -> ExtractedField:
    return next(field for field in api.document.extracted_fields if field.field_name == name)


# --- corrections ------------------------------------------------------------


def test_the_first_correction_keeps_what_ocr_read(api: Api) -> None:
    api.correct("loan_amount", "$60.00")
    api.correct("loan_amount", "$70.00")

    field = _field(api, "loan_amount")
    assert (field.original_value, field.value) == ("$50.00", "$70.00")


def test_a_human_value_is_never_recorded_as_what_ocr_read(api: Api) -> None:
    """OCR read nothing here. A second correction used to store the first one as
    the original, crediting OCR with a value a person typed."""
    api.correct("employer", "Acme")
    api.correct("employer", "Acme Holdings")

    field = _field(api, "employer")
    assert (field.original_value, field.value) == (None, "Acme Holdings")
    assert field.source == FieldSource.MANUAL


def test_a_corrected_ssn_is_masked_and_not_audited(api: Api) -> None:
    response = api.correct("ssn", "000-98-7654")

    assert response.status_code == 200
    assert response.json()["display_value"] == "••••"
    assert response.json()["was_corrected"] is True
    assert [event.action for event in api.events] == [AuditAction.FIELD_CORRECTED]
    assert "000-98-7654" not in str(api.events[0].detail)


def test_an_unknown_field_is_404(api: Api) -> None:
    assert api.correct("favourite_colour", "blue").status_code == 404


def test_a_quarantined_document_cannot_be_edited(api: Api) -> None:
    api.document.status = DocumentStatus.QUARANTINED

    assert api.correct("employer", "Acme").status_code == 422
    assert _field(api, "employer").value is None


# --- review and submission --------------------------------------------------


def test_a_review_applies_every_correction(api: Api) -> None:
    corrections = [
        {"field_name": "employer", "value": "Acme", "reason": "read from the scan"},
        {"field_name": "loan_amount", "value": "$60.00", "reason": "read from the scan"},
    ]

    response = api.call(
        "PATCH",
        f"/{api.document.id}/review",
        json={"note": "checked by hand", "corrections": corrections},
    )

    assert response.json()["corrections_applied"] == len(api.events) == 2


@pytest.mark.parametrize("path", ["review", "submit"])
@pytest.mark.parametrize("status", [DocumentStatus.QUEUED, DocumentStatus.QUARANTINED])
def test_an_unprocessed_document_cannot_be_decided(
    api: Api, path: str, status: DocumentStatus
) -> None:
    api.document.status = status
    method = "PATCH" if path == "review" else "POST"

    response = api.call(method, f"/{api.document.id}/{path}", json={"note": "looks fine"})

    assert response.status_code == 409
    assert api.document.status == status
    assert api.events == []


def test_submitting_accepts_a_document_under_review(api: Api) -> None:
    response = api.call("POST", f"/{api.document.id}/submit", json={"note": "attested"})

    assert response.status_code == 200
    assert api.document.status == DocumentStatus.VALIDATED
    assert [event.action for event in api.events] == [AuditAction.DOCUMENT_SUBMITTED]
    assert api.events[0].detail["previous_status"] == "REVIEW_REQUIRED"


def test_a_second_submission_is_refused(api: Api) -> None:
    api.submitted_before = True

    response = api.call("POST", f"/{api.document.id}/submit", json={"note": "attested"})

    assert response.status_code == 409
    assert api.events == []


@pytest.mark.parametrize("path", ["fields", "review"])
def test_a_submitted_document_can_no_longer_be_edited(api: Api, path: str) -> None:
    """The submission attests to the values. An edit after it would change what
    was attested, with the attestation still in place."""
    api.submitted_before = True
    correction = {"field_name": "loan_amount", "value": "$60.00", "reason": "read from the scan"}
    body = correction if path == "fields" else {"note": "late fix", "corrections": [correction]}

    response = api.call("PATCH", f"/{api.document.id}/{path}", json=body)

    assert response.status_code == 409
    assert _field(api, "loan_amount").value == "$50.00"
    assert api.events == []


# --- who may call -----------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/content"), ("PATCH", "/fields"), ("PATCH", "/review"), ("POST", "/submit")],
)
def test_an_uploader_cannot_read_or_decide(api: Api, method: str, path: str) -> None:
    body = {"json": {"note": "n" * 5}} if method != "GET" else {}

    assert api.call(method, f"/{api.document.id}{path}", "uploader", **body).status_code == 403
    assert api.events == []


# --- downloads --------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("loan.pdf", 'attachment; filename="loan.pdf"'),
        (
            "合同.pdf",
            "attachment; filename=\"__.pdf\"; filename*=UTF-8''%E5%90%88%E5%90%8C.pdf",
        ),
        (
            "Bücher.pdf",
            "attachment; filename=\"B_cher.pdf\"; filename*=UTF-8''B%C3%BCcher.pdf",
        ),
    ],
)
def test_a_download_is_an_attachment_whatever_its_name(api: Api, name: str, expected: str) -> None:
    api.document.original_filename = name

    response = api.call("GET", f"/{api.document.id}/content")

    assert response.status_code == 200
    assert response.content == CONTENT
    assert response.headers["content-disposition"] == expected
    assert response.headers["x-content-type-options"] == "nosniff"


# --- listing ----------------------------------------------------------------


def _cursor(payload: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        "not-base64!",
        _cursor([1]),
        _cursor({"ts": "2026-01-01T00:00:00+00:00"}),
        _cursor({"ts": "2026-01-01T00:00:00+00:00", "id": 5}),
        _cursor({"ts": "2026-01-01T00:00:00", "id": str(uuid.UUID(int=1))}),
    ],
    ids=["garbage", "list", "no-id", "number-id", "no-timezone"],
)
def test_a_bad_cursor_is_the_callers_error(api: Api, cursor: str) -> None:
    assert api.call("GET", f"?cursor={cursor}").status_code == 422


def test_a_page_hands_out_a_cursor_it_accepts(api: Api) -> None:
    other = _document()
    rows = MagicMock()
    rows.scalars.return_value.all.return_value = [api.document, other]
    api.session.execute = AsyncMock(return_value=rows)

    first = api.call("GET", "?limit=1").json()

    assert [item["id"] for item in first["items"]] == [str(api.document.id)]
    assert first["meta"]["has_more"] is True
    assert api.call("GET", f"?limit=1&cursor={first['meta']['next_cursor']}").status_code == 200


def _audit_events(count: int) -> list[AuditEvent]:
    return [
        AuditEvent(
            id=uuid.UUID(int=number),
            tenant_id="acme-lending",
            action=AuditAction.FIELD_CORRECTED,
            actor="reviewer",
            correlation_id="unit-correlation-0001",
            detail={},
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        for number in range(count, 0, -1)
    ]


@pytest.mark.parametrize(("stored", "more"), [(1, False), (2, False), (3, True)])
def test_the_audit_log_says_when_there_are_more_entries(api: Api, stored: int, more: bool) -> None:
    """It used to say there were none, even when the list was cut off."""
    rows = MagicMock()
    rows.scalars.return_value.all.return_value = _audit_events(stored)
    api.session.execute = AsyncMock(return_value=rows)

    page = api.call("GET", "?limit=2", resource="audit-logs").json()

    assert len(page["items"]) == min(stored, 2)
    assert page["meta"]["has_more"] is more
    assert (page["meta"]["next_cursor"] is not None) is more
    if more:
        following = f"?limit=2&cursor={page['meta']['next_cursor']}"
        assert api.call("GET", following, resource="audit-logs").status_code == 200


def test_the_audit_log_refuses_a_bad_cursor(api: Api) -> None:
    assert api.call("GET", "?cursor=not-base64!", resource="audit-logs").status_code == 422


def test_the_detail_view_masks_the_ssn(api: Api) -> None:
    fields = api.call("GET", f"/{api.document.id}").json()["extracted_fields"]

    assert {field["field_name"]: field["display_value"] for field in fields} == {
        "ssn": "••••",
        "employer": None,
        "loan_amount": "$50.00",
    }
