"""Local Tesseract adapter.

Real OCR against a local binary — no network, no vendor account. Tesseract
returns word-level confidences; a field gets the lowest one among its words, so
one doubtful word sends the document to a reviewer. The word itself is kept:
dropping it would store a shortened value that looks complete.

Field extraction is regex-over-full-text rather than layout-aware, which is a
genuine limitation: it works on the fixture set's labelled forms and would need
a layout model for arbitrary documents. Stated plainly here because a hidden
limitation in an OCR adapter becomes an unexplained accuracy cliff later.
"""

from __future__ import annotations

import asyncio
import csv
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Final

from securedox_shared import RULE_CATALOGUE, DocumentType, ExtractionResult
from worker.ocr.base import OcrAdapter, OcrError, OcrRequest, OcrTimeoutError, OcrUnprocessableError

#: Labels as they appear on the fixture forms, mapped to catalogue field names.
_FIELD_LABELS: Final[dict[DocumentType, dict[str, tuple[str, ...]]]] = {
    DocumentType.LOAN: {
        "applicant_name": ("applicant name", "applicant", "borrower"),
        "ssn": ("ssn", "social security", "social security number"),
        "loan_amount": ("loan amount", "amount requested", "principal"),
        "application_date": ("application date", "date of application", "dated"),
        "employer": ("employer", "current employer"),
    },
    DocumentType.INSURANCE: {
        "policy_number": ("policy number", "policy no", "policy #"),
        "insured_name": ("insured name", "insured", "policyholder"),
        "effective_date": ("effective date", "effective"),
        "claim_amount": ("claim amount", "amount claimed"),
    },
    DocumentType.MEDICAL: {
        "patient_mrn": ("mrn", "medical record number", "record number"),
        "patient_name": ("patient name", "patient"),
        "date_of_service": ("date of service", "service date", "dos"),
        "provider_npi": ("npi", "provider npi", "national provider"),
    },
    DocumentType.ONBOARDING: {
        "full_name": ("full name", "employee name", "name"),
        "start_date": ("start date", "commencement date"),
        "email": ("email", "work email", "e-mail"),
        "id_document_number": ("id number", "identification number", "document number"),
    },
}

#: The TSV columns that together identify one line of text.
_LINE_KEY: Final = ("page_num", "block_num", "par_num", "line_num")
_LINE_BREAK: Final = ("\n", -1.0)


class TesseractOcrAdapter(OcrAdapter):
    name = "tesseract"

    def __init__(self, *, timeout_seconds: int = 30, language: str = "eng") -> None:
        self._timeout = timeout_seconds
        self._language = language

    async def extract(self, request: OcrRequest) -> ExtractionResult:
        # Tesseract is CPU-bound and blocking: run it off the event loop or a
        # single large scan stalls every other job in the worker process.
        try:
            words = await asyncio.wait_for(
                asyncio.to_thread(self._run_tesseract, request.content, request.mime_type),
                timeout=self._timeout,
            )
        except TimeoutError as exc:
            raise OcrTimeoutError(f"Tesseract exceeded {self._timeout}s.") from exc

        text = " ".join(word for word, _ in words)

        fields: dict[str, str | None] = {}
        confidences: dict[str, float] = {}
        labels = _FIELD_LABELS[request.document_type]
        every_label = tuple(label for names in labels.values() for label in names)

        for rule in RULE_CATALOGUE[request.document_type]:
            found = self._find_labelled_value(text, labels.get(rule.field_name, ()), every_label)
            fields[rule.field_name] = found[0] if found else None
            confidences[rule.field_name] = self._lowest(words, *found[1]) if found else 0.0

        return ExtractionResult(
            document_id=request.document_id,
            provider=self.name,
            fields=fields,
            confidences=confidences,
            page_count=1,
            duration_ms=0,
            # Fields are found by their labels, not by the layout, so downstream
            # consumers are told not to over-trust them.
            degraded=True,
        )

    def _run_tesseract(self, content: bytes, mime_type: str) -> list[tuple[str, float]]:
        """Run the local Tesseract binary and return (word, confidence) pairs.

        A line break is a pair of its own, `_LINE_BREAK`: without it a value
        runs on into the next line's field.
        """
        executable = shutil.which("tesseract")
        if executable is None:
            raise OcrError(
                "Tesseract support is not installed in this image.",
                permanent=True,
                kind="not_installed",
            )

        if mime_type == "application/pdf":
            raise OcrUnprocessableError(
                "The tesseract adapter handles images only; rasterise PDFs first."
            )

        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(prefix="securedox-ocr-", suffix=".img") as image:
                image.write(content)
                image.flush()
                temp_path = Path(image.name)
                result = subprocess.run(  # noqa: S603 - executable is resolved via shutil.which
                    [executable, str(temp_path), "stdout", "-l", self._language, "tsv"],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=self._timeout,
                )
        except subprocess.TimeoutExpired as exc:
            raise OcrTimeoutError(f"Tesseract exceeded {self._timeout}s.") from exc
        except (OSError, subprocess.CalledProcessError) as exc:
            raise OcrUnprocessableError("Tesseract could not decode the image.") from exc
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

        words: list[tuple[str, float]] = []
        line: tuple[str | None, ...] | None = None
        # Tesseract does not quote, so a scanned quotation mark is only a character.
        rows = csv.DictReader(result.stdout.split("\n"), delimiter="\t", quoting=csv.QUOTE_NONE)
        for row in rows:
            cleaned = str(row.get("text", "")).strip()
            if cleaned:
                this_line = tuple(row.get(part) for part in _LINE_KEY)
                if line is not None and this_line != line:
                    words.append(_LINE_BREAK)
                line = this_line
                try:
                    confidence = float(row.get("conf", "-1"))
                except (TypeError, ValueError):
                    confidence = -1.0
                words.append((cleaned, confidence))
        return words

    @staticmethod
    def _find_labelled_value(
        text: str, labels: tuple[str, ...], every_label: tuple[str, ...] = ()
    ) -> tuple[str, tuple[int, int]] | None:
        """Take the text following a known label, up to the end of its line or
        to the next label on the same line, and where in `text` it stands.

        Stopping there matters: a name that runs on into the SSN beside it is
        stored in a field that nothing masks.
        """
        next_label = "|".join(re.escape(name) for name in every_label) or r"(?!)"
        for label in labels:
            pattern = re.compile(
                rf"{re.escape(label)}[ \t]*[:\-]?[ \t]*"
                rf"(.+?)(?=\s{{2,}}|$|\n|\s(?:{next_label})[ \t]*:)",
                re.IGNORECASE,
            )
            if match := pattern.search(text):
                value = match.group(1).strip()
                if value:
                    return value[:200], match.span(1)
        return None

    @staticmethod
    def _lowest(words: list[tuple[str, float]], start: int, end: int) -> float:
        """The lowest confidence among the words in this span of the text, which
        is the words joined by single spaces."""
        inside: list[float] = []
        position = 0
        for word, confidence in words:
            if (
                position < end
                and position + len(word) > start
                and (word, confidence) != _LINE_BREAK
            ):
                inside.append(confidence)
            position += len(word) + 1
        # Tesseract reports 0-100, and -1 for no reading; the pipeline works in 0.0-1.0.
        return min(max(min(inside, default=0.0) / 100.0, 0.0), 1.0)

    async def health(self) -> bool:
        executable = shutil.which("tesseract")
        if executable is None:
            return False
        try:
            await asyncio.to_thread(
                subprocess.run,
                [executable, "--version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return True
