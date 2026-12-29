"""RAG evaluation, and metamorphic relations of the retrieval under it."""

import json
import random
import subprocess
from pathlib import Path

import pytest

from qip.models import AnalysisRequest, CoverageGap, EvidenceRecord
from qip.pipeline import _validate_provider_result, run
from qip.providers import ProviderResult
from qip.rag import DATASET, evaluate, judge
from qip.retrieval import related, retrieve

ROOT = Path(__file__).resolve().parents[3]
QUERY = "worker/ocr/vendor.py"


def record(name: str, content: str) -> EvidenceRecord:
    return EvidenceRecord(id=f"repo:{name}", kind="repository", source_location=name, source_revision="h", content=content, provenance="repository")


CORPUS = [
    record("docs/ocr-runbook.md", "When the OCR vendor is down the worker retries, then parks the job."),
    record("worker/ocr/vendor.py", "class VendorOcrAdapter: calls the vendor and raises on a timeout"),
    record("docs/overview.md", "The platform has a worker, an api and a web app. " * 200),
    record("web/theme.css.md", "Colours and spacing for buttons"),
]


def names(records):
    return [item.source_location for item in records]


def test_scores_on_this_repository_stay_above_the_floor():
    result = evaluate(str(ROOT))
    assert result["status"] == "passed", result["failures"]


def test_a_repository_without_labels_is_not_measured(tmp_path):
    assert evaluate(str(tmp_path))["status"] == "not_measured"


@pytest.mark.parametrize("case", json.loads((ROOT / DATASET).read_text())["answers"], ids=lambda case: case["id"])
def test_the_judge_agrees_with_the_labels(case):
    verdict = judge(case["question"], case["evidence"], case["answer"])
    agrees = verdict == {"faithful": case["faithful"], "relevant": case["relevant"]}
    assert agrees == ("known_miss" not in case)


def test_one_invented_sentence_makes_a_faithful_answer_unfaithful():
    evidence = "The worker parks the job in the dead-letter queue."
    answer = "The worker parks the job in the dead-letter queue."
    assert judge("Where is the job parked?", evidence, answer)["faithful"]
    assert not judge("Where is the job parked?", evidence, answer + " Billing refunds the customer.")["faithful"]


def test_a_long_general_document_does_not_win_for_being_long():
    assert names(retrieve(CORPUS, QUERY))[:2] == ["worker/ocr/vendor.py", "docs/ocr-runbook.md"]


def test_corpus_order_does_not_change_the_result():
    shuffled = random.Random(7).sample(CORPUS, len(CORPUS))
    assert names(retrieve(shuffled, QUERY)) == names(retrieve(CORPUS, QUERY))


@pytest.mark.parametrize("query", [QUERY.upper(), "vendor.py ocr worker", f"{QUERY} {QUERY}"])
def test_case_order_and_repetition_of_the_query_do_not_change_the_result(query):
    assert names(retrieve(CORPUS, query)) == names(retrieve(CORPUS, QUERY))


def test_a_smaller_limit_is_the_start_of_a_larger_one():
    assert names(retrieve(CORPUS, QUERY, 2)) == names(retrieve(CORPUS, QUERY, 8))[:2]


def test_an_unrelated_document_is_never_retrieved():
    extra = record("notes/lunch.md", "Soup on Tuesday")
    assert "notes/lunch.md" not in names(retrieve([*CORPUS, extra], QUERY))
    assert retrieve([], QUERY) == []


def test_symbols_in_the_changed_file_find_what_its_path_cannot():
    guide = record("docs/parking.md", "What park_poison_message does and when to replay")
    corpus = [*CORPUS, guide]
    path = "worker/ocr/vendor.py"
    assert "docs/parking.md" not in names(related(corpus, {path: ""}))
    assert "docs/parking.md" in names(related(corpus, {path: "def park_poison_message(): ..."}))


def test_changed_files_do_not_take_a_related_files_place():
    assert QUERY not in names(related(CORPUS, {QUERY: CORPUS[1].content}))


def test_the_provider_is_shown_the_changed_file_and_what_relates_to_it(tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=tmp_path, check=True, capture_output=True)

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "parking.md").write_text("What park_poison_message does")
    (docs / "lunch.md").write_text("Soup on Tuesday")
    git("init")
    git("add", ".")
    git("commit", "-m", "one")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/worker.py").write_text("def park_poison_message(): ...")
    git("add", ".")
    git("commit", "-m", "two")
    seen = []

    class Spy:
        def analyze(self, components, tests, evidence):
            seen.extend(names(evidence))
            return ProviderResult([], "live")

    result = run(AnalysisRequest(repo=str(tmp_path), base="HEAD~1", head="HEAD", ai_enabled=True, evidence_paths=["docs", "src"]), Spy())
    assert result.ai_status == "live"
    assert seen == ["src/worker.py", "docs/parking.md"]


def test_every_changed_file_gets_a_say():
    corpus = [record(f"docs/ocr-{n}.md", "ocr vendor worker timeout") for n in range(20)] + [record("docs/billing.md", "Billing invoices")]
    changed = {"worker/ocr/vendor.py": "class VendorOcrAdapter: ...", "api/billing.py": "def invoices(): ..."}
    assert "docs/billing.md" in names(related(corpus, changed))
    assert names(related(corpus, dict(reversed(changed.items())))) == names(related(corpus, changed))


def test_a_provider_cannot_cite_evidence_it_was_not_shown():
    shown, hidden = CORPUS[0], CORPUS[1]
    gap = CoverageGap(component="c", scenario="s", severity="low", rationale="r", evidence_ids=[hidden.id], proposed_test_type="unit", expected_result="e", uncertainty="candidate")
    with pytest.raises(ValueError, match="unknown evidence"):
        _validate_provider_result(ProviderResult([gap], "live"), [shown], [], ["c"])
