"""Every file in test-documents/ against its agreed outcome
(tests/fixtures/golden/documents.json): fields, decision, and the reasons."""

from __future__ import annotations

from typing import Any

import pytest
from golden import ACCEPTED, DOCUMENTS, GOLDEN, read_and_validate

from app.core.config import get_settings
from app.services.intake import _looks_like


def test_every_test_document_has_an_agreed_outcome() -> None:
    files = {
        path.relative_to(DOCUMENTS).as_posix()
        for path in DOCUMENTS.rglob("*")
        if path.is_file() and not path.name.startswith(".")
    }

    assert {case["file"] for case in GOLDEN} == files


@pytest.mark.parametrize("case", ACCEPTED, ids=lambda case: case["file"])
async def test_a_document_gets_its_agreed_outcome(case: dict[str, Any]) -> None:
    content = (DOCUMENTS / case["file"]).read_bytes()

    fields, verdict = await read_and_validate(content, case["document_type"])

    assert fields == case["fields"]
    assert verdict.status.value == case["status"]
    assert [rule.rule_id for rule in verdict.evaluation.failures] == case["failed_rules"]
    assert list(verdict.low_confidence_fields) == case["review_fields"]


@pytest.mark.parametrize("case", GOLDEN, ids=lambda case: case["file"])
def test_the_upload_gate_agrees(case: dict[str, Any]) -> None:
    """The type and signature checks of the intake gate."""
    mime_type = case.get("mime_type", "application/pdf")
    content = (DOCUMENTS / case["file"]).read_bytes()

    accepted = mime_type in get_settings().allowed_mime_types and _looks_like(mime_type, content)

    assert accepted == (case["upload"] == "accepted")
