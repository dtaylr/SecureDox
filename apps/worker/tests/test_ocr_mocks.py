"""The OCR mocks are deterministic, and the vendor adapter handles its faults.

Every stack test rests on MockOcrAdapter giving the same answer for the same
bytes. The golden values below pin that across processes, machines and Python
versions: a change to them changes what every downstream suite sees.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid

import httpx
import pytest
from scripted_vendor import API_KEY, ScriptedVendor, Step, extraction

from securedox_shared import RULE_CATALOGUE, DocumentType, ExtractionResult
from worker.ocr import MockOcrAdapter, OcrAdapter, OcrError, OcrRequest

GOLDEN_CONTENT = b"%PDF-1.4\n% golden document\n"
GOLDEN_FIELDS = {
    "applicant_name": "Jordan Rivera",
    "ssn": "000-00-0000",
    "loan_amount": "$45,000.00",
    "application_date": "2026-01-15",
    "employer": "Contoso Manufacturing",
}
GOLDEN_CONFIDENCES = {
    "applicant_name": 0.82,
    "ssn": 0.82,
    "loan_amount": 0.82,
    "application_date": 0.9,
    "employer": 0.86,
}
GOLDEN_SHAPE = (1, 268, False)


def _request(
    content: bytes = GOLDEN_CONTENT, document_type: DocumentType = DocumentType.LOAN
) -> OcrRequest:
    return OcrRequest(
        document_id=uuid.UUID(int=1),
        document_type=document_type,
        content=content,
        mime_type="application/pdf",
    )


async def _read(adapter: OcrAdapter, request: OcrRequest | None = None) -> ExtractionResult:
    return await adapter.extract(request or _request())


# --- the mock adapter ------------------------------------------------------------


async def test_the_same_bytes_always_give_the_same_extraction() -> None:
    first = await _read(MockOcrAdapter(degradation_rate=0.5))
    second = await _read(MockOcrAdapter(degradation_rate=0.5))

    assert first == second


def test_the_extraction_does_not_depend_on_the_process() -> None:
    """hash() is salted per process; a mock built on it would pass the test above."""
    program = (
        "import asyncio, uuid\n"
        "from securedox_shared import DocumentType\n"
        "from worker.ocr import MockOcrAdapter, OcrRequest\n"
        "request = OcrRequest(document_id=uuid.UUID(int=1), document_type=DocumentType.LOAN,"
        f" content={GOLDEN_CONTENT!r}, mime_type='application/pdf')\n"
        "result = asyncio.run(MockOcrAdapter(degradation_rate=0.5).extract(request))\n"
        "print(result.model_dump_json())\n"
    )
    outputs = {
        subprocess.run(  # noqa: S603
            [sys.executable, "-c", program],
            env={
                **os.environ,
                "PYTHONHASHSEED": seed,
                "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
            },
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2")
    }

    assert len(outputs) == 1


async def test_golden_extraction() -> None:
    result = await _read(MockOcrAdapter())

    assert result.fields == GOLDEN_FIELDS
    assert result.confidences == pytest.approx(GOLDEN_CONFIDENCES)
    assert (result.page_count, result.duration_ms, result.degraded) == GOLDEN_SHAPE


async def test_degradation_is_repeatable_damage_not_noise() -> None:
    clean = await _read(MockOcrAdapter())
    damaged = await _read(MockOcrAdapter(degradation_rate=1.0))

    changed = {name for name in clean.fields if clean.fields[name] != damaged.fields[name]}
    assert changed == set(clean.fields)
    # The dangerous kind must be among them: a wrong value, reported confidently.
    assert any(damaged.fields[name] and damaged.confidences[name] >= 0.88 for name in changed)


async def test_a_fixture_block_is_read_back_exactly() -> None:
    block = {"fields": {"applicant_name": "A } brace", "ssn": None}, "confidences": {"ssn": 0.2}}
    content = b"%PDF-1.4\nSECUREDOX-FIXTURE:" + json.dumps(block).encode() + b"\n%%EOF\n"

    result = await _read(MockOcrAdapter(), _request(content))

    assert result.fields["applicant_name"] == "A } brace"
    assert result.fields["ssn"] is None
    assert result.confidences["ssn"] == 0.2
    assert result.degraded


@pytest.mark.parametrize("content", [b"", b"SECUREDOX-FIXTURE:{", b"SECUREDOX-FIXTURE:{x}"])
async def test_an_unreadable_document_is_a_permanent_error(content: bytes) -> None:
    with pytest.raises(OcrError) as error:
        await _read(MockOcrAdapter(), _request(content))

    assert error.value.permanent


# --- the vendor adapter, against a scripted vendor ---------------------------------


@pytest.mark.parametrize("document_type", list(DocumentType))
async def test_both_adapters_return_every_catalogue_field(document_type: DocumentType) -> None:
    """The rule engine relies on this, whichever provider is configured."""
    expected = {rule.field_name for rule in RULE_CATALOGUE[document_type]}
    request = _request(document_type=document_type)

    for adapter in (MockOcrAdapter(), ScriptedVendor([extraction({})]).adapter()):
        result = await _read(adapter, request)
        assert expected <= set(result.fields), adapter.name
        assert set(result.fields) == set(result.confidences), adapter.name


@pytest.mark.parametrize(
    ("step", "kind", "permanent"),
    [
        ("timeout", "timeout", False),
        ("refused", "transport", False),
        (429, "http_429", False),
        (503, "http_503", False),
        (401, "http_401", True),
        (422, "unprocessable", True),
        (httpx.Response(200, text="<html>"), "bad_payload", False),
        (httpx.Response(200, json={"results": {}}), "schema_drift", False),
    ],
)
async def test_a_vendor_fault_is_classified(step: Step, kind: str, permanent: bool) -> None:
    vendor = ScriptedVendor([step])

    with pytest.raises(OcrError) as error:
        await _read(vendor.adapter())

    assert (error.value.kind, error.value.permanent) == (kind, permanent)
    assert API_KEY not in str(error.value)
    assert vendor.finished


async def test_the_vendor_recovers_after_faults() -> None:
    vendor = ScriptedVendor([503, "timeout", extraction({"applicant_name": "Jordan Rivera"})])
    adapter = vendor.adapter()

    for _ in range(2):
        with pytest.raises(OcrError):
            await _read(adapter)
    result = await _read(adapter)

    assert result.fields["applicant_name"] == "Jordan Rivera"
    assert vendor.finished
    assert [request.headers["Authorization"] for request in vendor.requests] == [
        f"Bearer {API_KEY}"
    ] * 3
