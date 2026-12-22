from __future__ import annotations

import subprocess

import pytest

from worker.ocr.base import OcrError
from worker.ocr.tesseract import TesseractOcrAdapter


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

    assert adapter._run_tesseract(b"image bytes", "image/png") == [
        ("Applicant", 87.5)
    ]


def test_run_tesseract_reports_missing_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = TesseractOcrAdapter()
    monkeypatch.setattr("worker.ocr.tesseract.shutil.which", lambda name: None)

    with pytest.raises(OcrError, match="Tesseract support is not installed"):
        adapter._run_tesseract(b"image bytes", "image/png")
