"""RAG evaluation: is the right evidence found, and do answers stick to it?

    context relevance   recall@8 and mean reciprocal rank of `related` over the
                        labelled changes in benchmarks/rag.json
    faithfulness        every sentence of an answer is supported by its evidence
    answer relevance    the answer addresses the question that was asked

Faithfulness and answer relevance are judged by word overlap: free, repeatable
and offline, but blind to an answer that reuses the evidence's words to say the
opposite. The labelled answers record that miss. QIP has no live model, so the
labelled answers measure the judge, not a model. Once a provider is connected,
`judge` is what its answers go through.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .analysis import dependencies, neighbours
from .git import read_blobs
from .models import AnalysisRequest
from .retrieval import ingest, related, terms

DATASET = "tools/qip/benchmarks/rag.json"
RESULTS = Path("reports/rag-evaluation.json")
TOP = 8
#: Share of a sentence's words that the evidence must contain.
SUPPORTED = 0.6
#: Share of the question's words that the answer must address.
ON_TOPIC = 0.2
STOPWORDS = frozenset(
    "the and are was were for from with that this then than when what which who how can has have had its "
    "into onto after before every all any but not does did will would been being".split()
)


def _words(text: str) -> set[str]:
    # A plural or a verb ending is not a different claim.
    return {re.sub(r"(?:ies|es|ed|s|e|y)$", "", word) for word in terms(text) if word not in STOPWORDS}


def judge(question: str, evidence: str, answer: str) -> dict[str, bool]:
    known, numbers = _words(evidence), set(re.findall(r"\d+", evidence))
    sentences = [part for part in re.split(r"(?<=[.!?])\s+", answer.strip()) if _words(part)]

    def supported(sentence: str) -> bool:
        words = _words(sentence)
        return set(re.findall(r"\d+", sentence)) <= numbers and len(words & known) / len(words) >= SUPPORTED

    asked = _words(question)
    return {
        "faithful": bool(sentences) and all(supported(sentence) for sentence in sentences),
        "relevant": bool(asked) and len(asked & _words(answer)) / len(asked) >= ON_TOPIC,
    }


def evaluate(repo: str) -> dict:
    path = Path(repo, DATASET)
    if not path.is_file():
        return {"status": "not_measured", "reason": f"{DATASET} is not in this repository"}
    dataset = json.loads(path.read_text())
    records = ingest(repo, "HEAD", AnalysisRequest().evidence_paths)
    known = {record.source_location for record in records}
    paths = [case["changed"] for case in dataset["retrieval"]]
    sources = read_blobs(Path(repo), "HEAD", paths)
    near = neighbours(dependencies(repo, [], "HEAD"), paths)

    failures: list[str] = []
    recalls: list[float] = []
    ranks: list[float] = []
    for case in dataset["retrieval"]:
        relevant = set(case["relevant"])
        failures += [f"label is stale, no such file: {name}" for name in sorted(relevant - known)]
        changed = {case["changed"]: sources.get(case["changed"], "")}
        found = [record.source_location for record in related(records, changed, TOP, near)]
        recalls.append(len(relevant & set(found)) / len(relevant))
        ranks.append(next((1 / place for place, name in enumerate(found, 1) if name in relevant), 0.0))

    judged = correct = 0
    misses: list[str] = []
    for case in dataset["answers"]:
        verdict = judge(case["question"], case["evidence"], case["answer"])
        right = all(verdict[key] == case[key] for key in ("faithful", "relevant"))
        if "known_miss" in case:
            misses.append(case["id"])
            if right:
                failures.append(f"{case['id']} is judged correctly now: remove its known_miss")
            continue
        judged += 1
        correct += right
        if not right:
            failures.append(f"judge is wrong about {case['id']}: {verdict}")

    metrics = {
        "recall_at_8": round(sum(recalls) / len(recalls), 3),
        "mean_reciprocal_rank": round(sum(ranks) / len(ranks), 3),
        "judge_accuracy": round(correct / judged, 3),
    }
    minimum = dataset["minimum"]
    failures += [f"{name} {value} is below {minimum[name]}" for name, value in metrics.items() if value < minimum[name]]
    return {
        "status": "failed" if failures else "passed",
        "metrics": metrics,
        "minimum": minimum,
        "sample_size": {"retrieval": len(recalls), "answers": judged},
        "known_misses": misses,
        "failures": failures,
    }


def write_results(result: dict) -> None:
    """For the run dashboard, and a table on the workflow run's page."""
    if result["status"] == "not_measured":
        return
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    RESULTS.write_text(json.dumps(result, indent=2) + "\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        rows = [f"| {name} | {value} | {result['minimum'][name]} |" for name, value in result["metrics"].items()]
        lines = [f"## RAG evaluation: {result['status']}", "", "| Metric | Score | Minimum |", "| --- | --- | --- |", *rows, ""]
        lines += [f"- {failure}" for failure in result["failures"]]
        with open(summary, "a") as handle:
            handle.write("\n".join(lines) + "\n")
