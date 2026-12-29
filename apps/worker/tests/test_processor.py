"""What becomes of one document: the processor against an in-memory session.

The database's own guarantees (row locks, constraints) are proven on the real
stack by tests/db and tests/scale. These prove the decisions around them.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from scripted_vendor import ScriptedVendor, extraction

from app.models import AuditEvent, Document, ExtractedField, ValidationResult
from app.services.queue import build_job
from app.services.storage import InMemoryStorage
from securedox_shared import AuditAction, DocumentStatus, DocumentType, FieldSource, IntakeJob
from worker.ocr import OcrError
from worker.processor import DocumentProcessor, ProcessingOutcome
from worker.rules import RuleRunner

CONTENT = b"%PDF- a loan application"
FIELDS: dict[str, str | None] = {
    "applicant_name": "Dana Whitfield",
    "ssn": "000-12-3456",
    "loan_amount": "$5,000.00",
    "application_date": "2026-01-02",
    "employer": "Acme",
}


class Bench:
    """One stored document, a session that remembers, and a scripted vendor."""

    def __init__(self, status: DocumentStatus = DocumentStatus.QUEUED) -> None:
        self.storage = InMemoryStorage()
        self.document = Document(
            id=uuid.uuid4(),
            tenant_id="acme-lending",
            document_type=DocumentType.LOAN,
            status=status,
            original_filename="loan.pdf",
            mime_type="application/pdf",
            size_bytes=len(CONTENT),
            checksum_sha256=hashlib.sha256(CONTENT).hexdigest(),
            storage_key="acme-lending/loan.pdf",
            correlation_id="corr-processor",
        )
        self.added: list[Any] = []
        self.session = MagicMock()
        self.session.add = self.added.append
        self.session.execute = AsyncMock(
            return_value=MagicMock(scalar_one_or_none=lambda: self.document)
        )
        for name in ("commit", "flush", "refresh"):
            setattr(self.session, name, AsyncMock())

    def job(self) -> IntakeJob:
        return build_job(
            document_id=self.document.id,
            tenant_id=self.document.tenant_id,
            document_type=self.document.document_type,
            storage_key=self.document.storage_key,
            mime_type=self.document.mime_type,
            checksum_sha256=self.document.checksum_sha256,
            correlation_id=self.document.correlation_id,
        )

    async def process(self, vendor: ScriptedVendor, stored: bytes = CONTENT) -> ProcessingOutcome:
        await self.storage.put(self.document.storage_key, stored)
        processor = DocumentProcessor(
            storage=self.storage, ocr=vendor.adapter(), rules=RuleRunner()
        )
        return await processor.process(self.session, self.job())

    @property
    def actions(self) -> list[AuditAction]:
        return [row.action for row in self.added if isinstance(row, AuditEvent)]


async def test_a_good_document_is_validated_with_its_evidence() -> None:
    bench = Bench()

    outcome = await bench.process(ScriptedVendor([extraction(FIELDS)]))

    assert outcome.status == bench.document.status == DocumentStatus.VALIDATED
    assert bench.actions == [
        AuditAction.EXTRACTION_STARTED,
        AuditAction.EXTRACTION_COMPLETED,
        AuditAction.VALIDATION_COMPLETED,
    ]
    stored = {row.field_name: row for row in bench.added if isinstance(row, ExtractedField)}
    assert {name: row.value for name, row in stored.items()} == FIELDS
    assert [name for name, row in stored.items() if row.is_pii] == ["ssn"]
    assert len([row for row in bench.added if isinstance(row, ValidationResult)]) == len(FIELDS)
    assert bench.document.processed_at is not None


async def test_the_audit_trail_never_holds_an_extracted_value() -> None:
    bench = Bench()

    await bench.process(ScriptedVendor([extraction(FIELDS)]))

    trail = str([row.detail for row in bench.added if isinstance(row, AuditEvent)])
    assert not [value for value in FIELDS.values() if value and value in trail]


@pytest.mark.parametrize("status", [DocumentStatus.QUEUED, DocumentStatus.EXTRACTING])
async def test_tampered_bytes_are_quarantined_and_never_read(status: DocumentStatus) -> None:
    """EXTRACTING is a redelivery: the first worker died during OCR."""
    bench = Bench(status)
    vendor = ScriptedVendor([])

    outcome = await bench.process(vendor, stored=CONTENT + b"tampered")

    assert outcome.status == bench.document.status == DocumentStatus.QUARANTINED
    assert bench.actions == [AuditAction.DOCUMENT_QUARANTINED]
    assert vendor.requests == []


async def test_a_rejected_document_says_why() -> None:
    bench = Bench()

    outcome = await bench.process(ScriptedVendor([extraction({**FIELDS, "ssn": "12"})]))

    assert outcome.status == DocumentStatus.REJECTED
    assert "LOAN-002" in str(bench.document.rejection_reason)
    assert bench.actions[-1] == AuditAction.DOCUMENT_REJECTED


async def test_a_permanent_ocr_failure_ends_the_document() -> None:
    bench = Bench()

    outcome = await bench.process(ScriptedVendor([422]))

    assert outcome.status == bench.document.status == DocumentStatus.FAILED
    assert bench.actions[-1] == AuditAction.PROCESSING_FAILED


async def test_a_transient_ocr_failure_is_left_to_the_retry_policy() -> None:
    bench = Bench()

    with pytest.raises(OcrError):
        await bench.process(ScriptedVendor([503]))

    assert bench.document.status == DocumentStatus.EXTRACTING


async def test_a_finished_document_is_not_processed_again() -> None:
    bench = Bench(DocumentStatus.VALIDATED)

    outcome = await bench.process(ScriptedVendor([]))

    assert outcome.status == DocumentStatus.VALIDATED
    assert bench.added == []


async def test_a_worker_that_lost_the_document_writes_nothing_over_it() -> None:
    bench = Bench()
    reads = 0

    async def refresh(document: Document, **_: object) -> None:
        nonlocal reads
        reads += 1
        if reads == 2:  # after OCR: another worker has finished it
            document.status = DocumentStatus.REJECTED

    bench.session.refresh = refresh

    outcome = await bench.process(ScriptedVendor([extraction(FIELDS)]))

    assert outcome.status == DocumentStatus.REJECTED
    assert not [row for row in bench.added if isinstance(row, ExtractedField)]


async def test_a_document_costs_no_more_round_trips_than_it_needs() -> None:
    """One worker process is limited by one core, and this is its hot path.

    Reloading the child rows at every locked re-read, and writing each status
    step separately, once made a document cost about 40% more. The backlog then
    outgrew its limit under the release load test and uploads were refused.
    """
    bench = Bench()

    await bench.process(ScriptedVendor([extraction(FIELDS)]))

    rereads = [call.kwargs for call in bench.session.refresh.await_args_list]
    assert [read["with_for_update"] for read in rereads] == [True, True]
    children = {"extracted_fields", "validation_results"}
    assert [children & set(read["attribute_names"]) for read in rereads] == [set(), children]
    assert all("status" in read["attribute_names"] for read in rereads)
    # The read, the claim, the result: each written once, by its commit.
    assert bench.session.commit.await_count == 3
    bench.session.flush.assert_not_awaited()


@pytest.mark.parametrize("ocr_read", [None, "Acmee"])
async def test_a_human_correction_outranks_a_second_extraction(ocr_read: str | None) -> None:
    """Also when OCR had read nothing, so there is no original value to keep."""
    bench = Bench(DocumentStatus.EXTRACTING)
    bench.document.extracted_fields = [
        ExtractedField(
            field_name="employer",
            value="Acme Holdings",
            original_value=ocr_read,
            confidence=0.4,
            source=FieldSource.MANUAL,
        )
    ]

    await bench.process(ScriptedVendor([extraction(FIELDS)]))

    assert bench.document.extracted_fields[0].value == "Acme Holdings"


@pytest.mark.parametrize(
    "payload",
    [{"fields": None}, {"fields": []}, {"fields": {"ssn": "000-12-3456"}}, {}, []],
    ids=["null", "list", "bare-value", "missing", "not-an-object"],
)
async def test_a_malformed_vendor_reply_is_named_as_schema_drift(payload: object) -> None:
    with pytest.raises(OcrError) as failure:
        await Bench().process(ScriptedVendor([httpx.Response(200, json=payload)]))

    assert failure.value.kind == "schema_drift"


async def test_bad_vendor_metadata_does_not_lose_a_good_extraction() -> None:
    bench = Bench()
    fields = {name: {"value": value, "confidence": 0.95} for name, value in FIELDS.items()}
    reply = {"fields": fields, "page_count": None, "duration_ms": "soon"}

    outcome = await bench.process(ScriptedVendor([httpx.Response(200, json=reply)]))

    assert outcome.status == DocumentStatus.VALIDATED
    assert bench.document.page_count == 1


async def test_a_confidence_that_is_not_a_number_is_stored_as_zero() -> None:
    """The database refuses NaN, which would fail the whole document."""
    bench = Bench()
    fields = {name: {"value": value, "confidence": "nan"} for name, value in FIELDS.items()}

    await bench.process(ScriptedVendor([httpx.Response(200, json={"fields": fields})]))

    assert {row.confidence for row in bench.added if isinstance(row, ExtractedField)} == {0.0}
