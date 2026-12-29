"""Metamorphic tests: change the input in a known way, check how the decision moves.

They need no expected output, so they hold for documents nobody has labelled:
a rename must not change a decision, and a worse scan must never improve one.
Each relation runs over every accepted golden document.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from golden import ACCEPTED, DOCUMENTS, read_and_validate
from scripted_vendor import ScriptedVendor

from securedox_shared import DocumentType, evaluate
from worker.ocr import OcrRequest
from worker.rules import RuleRunner

MARKER = b"SECUREDOX-FIXTURE:"
#: From best to worst for the person who sent the document.
RANK = {"VALIDATED": 0, "REVIEW_REQUIRED": 1, "REJECTED": 2}
NAME_FIELDS = {"applicant_name", "insured_name", "patient_name", "full_name"}

every_document = pytest.mark.parametrize("case", ACCEPTED, ids=lambda case: case["file"])


def _block(case: dict[str, Any]) -> dict[str, Any]:
    content = (DOCUMENTS / case["file"]).read_bytes()
    parsed: dict[str, Any] = json.JSONDecoder().raw_decode(content.split(MARKER, 1)[1].decode())[0]
    return parsed


def _document(block: dict[str, Any], comment: str = "") -> bytes:
    return b"%PDF-1.4\n" + comment.encode() + MARKER + json.dumps(block).encode() + b"\n%%EOF\n"


async def _decide(case: dict[str, Any], content: bytes) -> tuple[str, list[str]]:
    _, verdict = await read_and_validate(content, case["document_type"])
    return verdict.status.value, [rule.rule_id for rule in verdict.evaluation.failures]


@every_document
async def test_bytes_outside_the_data_do_not_change_the_decision(case: dict[str, Any]) -> None:
    block = _block(case)

    assert await _decide(case, _document(block, "% scanned again\n")) == await _decide(
        case, _document(block)
    )


@every_document
async def test_field_order_does_not_change_the_decision(case: dict[str, Any]) -> None:
    block = _block(case)
    reordered = {
        "confidences": block["confidences"],
        "fields": dict(reversed(block["fields"].items())),
    }

    assert await _decide(case, _document(reordered)) == await _decide(case, _document(block))


@every_document
@pytest.mark.parametrize("name", ["Nguyễn Thị Minh", "O'Brien-Okonkwo", "محمد علي", "Li"])
async def test_the_name_of_the_person_does_not_change_the_decision(
    case: dict[str, Any], name: str
) -> None:
    block = _block(case)
    renamed = {
        field: name if field in NAME_FIELDS else value for field, value in block["fields"].items()
    }
    assert renamed != block["fields"]

    assert await _decide(case, _document({**block, "fields": renamed})) == await _decide(
        case, _document(block)
    )


@every_document
async def test_a_less_certain_scan_never_gets_a_better_decision(case: dict[str, Any]) -> None:
    block = _block(case)
    original, _ = await _decide(case, _document(block))

    for field in block["fields"]:
        before = original
        # Each step against the one before it, so a dip in the middle shows.
        for factor in (0.9, 0.75, 0.5, 0.1):
            confidences = {**block["confidences"]}
            confidences[field] *= factor
            after, _ = await _decide(case, _document({**block, "confidences": confidences}))
            assert RANK[after] >= RANK[before], (field, factor)
            before = after


@every_document
async def test_a_missing_field_never_gets_a_better_decision(case: dict[str, Any]) -> None:
    block = _block(case)
    before, failed_before = await _decide(case, _document(block))

    for field in block["fields"]:
        without = {
            "fields": {**block["fields"], field: None},
            "confidences": {**block["confidences"], field: 0.0},
        }
        after, failed_after = await _decide(case, _document(without))
        assert set(failed_after) >= set(failed_before), field
        assert RANK[after] >= RANK[before], field


@pytest.mark.parametrize("confidence", [None, "n/a", 0, "nan"])
async def test_a_value_without_a_confidence_is_not_trusted(confidence: object) -> None:
    """The vendor adapter reads a missing or malformed confidence as 0."""
    kind = DocumentType.LOAN
    fields = {
        name: {"value": value, "confidence": confidence}
        for name, value in ACCEPTED[0]["fields"].items()
    }
    vendor = ScriptedVendor([httpx.Response(200, json={"fields": fields})])
    request = OcrRequest(
        document_id=uuid.UUID(int=1),
        document_type=kind,
        content=b"%PDF-",
        mime_type="application/pdf",
    )

    verdict = RuleRunner().run(kind, await vendor.adapter().extract(request))

    assert verdict.status.value == "REVIEW_REQUIRED"
    assert set(verdict.low_confidence_fields) == set(fields)


async def test_an_absent_optional_field_needs_no_review() -> None:
    """Nothing was read, so there is nothing for a reviewer to check."""
    case = ACCEPTED[0]
    block = _block(case)
    without = {
        "fields": {**block["fields"], "employer": None},
        "confidences": {**block["confidences"], "employer": 0.0},
    }

    assert await _decide(case, _document(without)) == ("VALIDATED", [])


def test_digits_of_another_script_are_not_an_ssn() -> None:
    """They look like a match to a lenient pattern, and no other system can read them."""
    values = {
        **ACCEPTED[0]["fields"],
        "ssn": "\u0660\u0660\u0660-\u0661\u0662-\u0663\u0664\u0665\u0666",
    }

    assert "LOAN-002" in [o.rule_id for o in evaluate(DocumentType.LOAN, values).failures]


@pytest.mark.parametrize(
    ("email", "accepted"),
    [
        ("priya.nair@example.com", True),
        ("priya.nair@example.COM", True),
        ("Priya.Nair@Example.Com", True),
        ("priya.nair@example", False),
        ("priya.nair@example.C0M", False),
        ("priya nair@example.COM", False),
    ],
)
def test_the_case_of_an_email_domain_does_not_matter(email: str, accepted: bool) -> None:
    """Domain names are not case-sensitive; scanned forms are often in capitals."""
    outcomes = evaluate(DocumentType.ONBOARDING, {"email": email}).outcomes

    assert [o.passed for o in outcomes if o.field_name == "email"] == [accepted]
