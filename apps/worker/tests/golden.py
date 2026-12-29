"""The golden dataset, and the read-and-validate path it is checked through."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from securedox_shared import DocumentType
from worker.ocr import MockOcrAdapter, OcrRequest
from worker.rules import RuleRunner, ValidationVerdict

ROOT = Path(__file__).resolve().parents[3]
DOCUMENTS = ROOT / "test-documents"
GOLDEN: list[dict[str, Any]] = json.loads(
    (ROOT / "tests/fixtures/golden/documents.json").read_text()
)["documents"]
ACCEPTED = [case for case in GOLDEN if case["upload"] == "accepted"]


async def read_and_validate(
    content: bytes, document_type: str
) -> tuple[dict[str, str | None], ValidationVerdict]:
    """What the worker does with a document, without its queue and database."""
    kind = DocumentType(document_type)
    extraction = await MockOcrAdapter().extract(
        OcrRequest(
            document_id=uuid.UUID(int=1),
            document_type=kind,
            content=content,
            mime_type="application/pdf",
        )
    )
    return extraction.fields, RuleRunner().run(kind, extraction)
