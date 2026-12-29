from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from pathlib import Path

from .analysis import _module
from .git import GitError, list_files, read_blobs, symbols_in
from .models import EvidenceRecord

SKIP_DIRS = {".git", ".venv", ".qip-venv", "node_modules", "dist", "build", ".pytest_cache", "__pycache__", ".mypy_cache"}


def ingest(repo: str, revision: str, paths: list[str] | None = None) -> list[EvidenceRecord]:
    root = Path(repo)
    allowed = paths or ["README.md", "docs", "tests", "apps", "packages", "security/policies"]
    try:
        tracked = list_files(root, revision, *allowed)
    except GitError:
        return []
    records = []
    readable = [rel for rel in tracked if Path(rel).suffix.lower() in {".md", ".py", ".ts", ".tsx", ".json", ".yml", ".yaml"}]
    for rel, content in read_blobs(root, revision, readable).items():
        digest = hashlib.sha256(f"{revision}:{rel}".encode()).hexdigest()[:12]
        records.append(EvidenceRecord(id=f"repo:{digest}", kind="repository", source_location=rel, source_revision=revision, content=content[:20_000], provenance="repository"))
    return records


def terms(text: str) -> list[str]:
    """Lowercase words of three letters or more; paths and camelCase are split."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text).lower()
    return [word for word in re.findall(r"[a-z][a-z0-9]+", spaced) if len(word) > 2]


class _Index:
    """BM25 with its usual constants. Rare words count for more, and a long file
    does not win for being long."""

    def __init__(self, records: list[EvidenceRecord]) -> None:
        self.records = records
        self.counts = [Counter(terms(f"{record.source_location} {record.content}")) for record in records]
        self.lengths = [sum(count.values()) for count in self.counts]
        self.average = sum(self.lengths) / (len(records) or 1) or 1.0
        self.containing = Counter(term for count in self.counts for term in count)

    def search(self, query: str) -> list[EvidenceRecord]:
        k1, b = 1.2, 0.75
        wanted = sorted(set(terms(query)))
        scored = []
        for record, count, length in zip(self.records, self.counts, self.lengths, strict=True):
            score = 0.0
            for term in wanted:
                if term in count:
                    rarity = math.log(1 + (len(self.records) - self.containing[term] + 0.5) / (self.containing[term] + 0.5))
                    score += rarity * count[term] * (k1 + 1) / (count[term] + k1 * (1 - b + b * length / self.average))
            scored.append((round(score, 9), record))
        return [record for score, record in sorted(scored, key=lambda item: (-item[0], item[1].id)) if score > 0]


def retrieve(records: list[EvidenceRecord], query: str, limit: int = 8) -> list[EvidenceRecord]:
    return _Index(records).search(query)[:limit]


def related(records: list[EvidenceRecord], changed: dict[str, str], limit: int = 8, near: dict[str, set[str]] | None = None) -> list[EvidenceRecord]:
    """The files a reviewer of a change needs beside it. `changed` maps each
    changed path to its text, which is empty for a deleted file.

    Each changed file is searched for twice: by its path, and by its path, symbol
    names and opening lines. `near` (from `analysis.neighbours`) adds a third
    ranking: the files that import it or that it imports. The rankings are joined
    by reciprocal rank, so a large file or a large change does not drown the
    others. The changed files are left out. Quality is measured by `qip evaluate`
    (benchmarks/rag.json).
    """
    index = _Index(records)
    scores: Counter[str] = Counter()
    by_id = {record.id: record for record in records}
    for path, source in changed.items():
        names = " ".join(symbol.name for symbol in symbols_in(path, source))
        rankings = [
            [record for record in index.search(query) if record.source_location not in changed]
            for query in (path, f"{path} {names} {source[:600]}")
        ]
        linked = (near or {}).get(path, set())
        rankings.append([record for record in rankings[1] if _module(record.source_location) in linked])
        for ranking in rankings:
            for place, record in enumerate(ranking[:50]):
                scores[record.id] += 1 / (60 + place)
    ranked = sorted(scores, key=lambda key: (-round(scores[key], 12), key))
    return [by_id[key] for key in ranked[:limit]]
