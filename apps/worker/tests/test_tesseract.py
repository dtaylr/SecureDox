from __future__ import annotations

import subprocess
import uuid

import pytest

from securedox_shared import DocumentStatus, DocumentType, ExtractionResult
from worker.ocr.base import OcrError, OcrRequest, OcrTimeoutError, OcrUnprocessableError
from worker.ocr.tesseract import TesseractOcrAdapter
from worker.rules.runner import RuleRunner


def test_run_tesseract_parses_tsv(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = TesseractOcrAdapter()
    monkeypatch.setattr("worker.ocr.tesseract.shutil.which", lambda name: "/usr/bin/tesseract")

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            "5\t1\t1\t1\t1\t1\t0\t0\t10\t10\t87.5\tApplicant\n",
            stderr="",
        )

    monkeypatch.setattr("worker.ocr.tesseract.subprocess.run", fake_run)

    assert adapter._run_tesseract(b"image bytes", "image/png") == [("Applicant", 87.5)]


def test_run_tesseract_reports_missing_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = TesseractOcrAdapter()
    monkeypatch.setattr("worker.ocr.tesseract.shutil.which", lambda name: None)

    with pytest.raises(OcrError, match="Tesseract support is not installed"):
        adapter._run_tesseract(b"image bytes", "image/png")


def _scan(
    monkeypatch: pytest.MonkeyPatch, *lines: str, doubtful: dict[str, str] | None = None
) -> None:
    """Make the binary answer with these lines of text, as its TSV output. It is
    95% sure of every word except the `doubtful` ones."""
    sure = doubtful or {}
    columns = "level page_num block_num par_num line_num word_num left top width height conf text"
    rows = [columns.replace(" ", "\t")]
    for number, line in enumerate(lines, 1):
        rows += [
            "\t".join(
                ["5", "1", "1", "1", str(number), str(place), *"0000", sure.get(word, "95"), word]
            )
            for place, word in enumerate(line.split(), 1)
        ]
    monkeypatch.setattr("worker.ocr.tesseract.shutil.which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(
        "worker.ocr.tesseract.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "\n".join(rows) + "\n", ""),
    )


async def _extract(mime_type: str = "image/png") -> ExtractionResult:
    request = OcrRequest(
        document_id=uuid.UUID(int=1),
        document_type=DocumentType.LOAN,
        mime_type=mime_type,
        content=b"image bytes",
    )
    return await TesseractOcrAdapter().extract(request)


async def _read(mime_type: str = "image/png") -> dict[str, str | None]:
    return (await _extract(mime_type)).fields


EXPECTED = {
    "applicant_name": "Dana Whitfield",
    "ssn": "000-12-3456",
    "loan_amount": "$5,000.00",
    "application_date": "2026-01-02",
    "employer": "Acme",
}


async def test_each_line_ends_its_own_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name that ran on into the next line stored the SSN in an unmasked field."""
    _scan(
        monkeypatch,
        "Applicant Name: Dana Whitfield",
        "SSN: 000-12-3456",
        "Loan Amount: $5,000.00",
        "Application Date: 2026-01-02",
        "Employer: Acme",
    )

    assert await _read() == EXPECTED


async def test_fields_side_by_side_on_one_line_stay_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    _scan(
        monkeypatch,
        "Applicant Name: Dana Whitfield SSN: 000-12-3456",
        "Loan Amount: $5,000.00 Application Date: 2026-01-02 Employer: Acme",
    )

    assert await _read() == EXPECTED


async def test_an_empty_field_does_not_take_the_next_line(monkeypatch: pytest.MonkeyPatch) -> None:
    _scan(monkeypatch, "Employer:", "SSN: 000-12-3456")

    fields = await _read()

    assert fields["employer"] is None
    assert fields["ssn"] == "000-12-3456"


async def test_a_scanned_quotation_mark_does_not_swallow_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scan(monkeypatch, 'Employer: "Acme', "SSN: 000-12-3456")

    assert (await _read())["ssn"] == "000-12-3456"


@pytest.mark.parametrize("confidence", ["12", "-1", "79"])
async def test_one_doubtful_word_sends_the_document_to_a_reviewer(
    monkeypatch: pytest.MonkeyPatch, confidence: str
) -> None:
    """The confidence used to be the page's average, without its worst words: a
    guessed word in a clean scan was accepted as certain."""
    _scan(
        monkeypatch,
        "Applicant Name: Dana Whitfield",
        "SSN: 000-12-3456",
        "Loan Amount: $5,000.00",
        "Application Date: 2026-01-02",
        "Employer: Acme",
        doubtful={"Whitfield": confidence},
    )

    result = await _extract()
    verdict = RuleRunner().run(DocumentType.LOAN, result)

    assert result.fields == EXPECTED
    assert result.confidences["applicant_name"] == max(float(confidence), 0) / 100
    assert result.confidences["ssn"] == 0.95
    assert verdict.status == DocumentStatus.REVIEW_REQUIRED
    assert verdict.low_confidence_fields == ("applicant_name",)


async def test_a_doubtful_label_does_not_cast_doubt_on_the_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scan(monkeypatch, "Employer: Acme SSN: 000-12-3456", doubtful={"SSN:": "10"})

    result = await _extract()

    assert (result.confidences["employer"], result.confidences["ssn"]) == (0.95, 0.95)


async def test_a_pdf_is_refused_as_unprocessable(monkeypatch: pytest.MonkeyPatch) -> None:
    _scan(monkeypatch)

    with pytest.raises(OcrUnprocessableError):
        await _read("application/pdf")


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (subprocess.TimeoutExpired("tesseract", 30), OcrTimeoutError),
        (subprocess.CalledProcessError(1, "tesseract"), OcrUnprocessableError),
        (OSError("no such device"), OcrUnprocessableError),
    ],
)
async def test_a_failing_binary_is_reported_by_kind(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, expected: type[OcrError]
) -> None:
    _scan(monkeypatch)

    def fail(*args: object, **kwargs: object) -> None:
        raise failure

    monkeypatch.setattr("worker.ocr.tesseract.subprocess.run", fail)

    with pytest.raises(expected):
        await _read()
