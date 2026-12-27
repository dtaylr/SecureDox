from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from .git import GitError, list_files, read_blobs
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


def retrieve(records: list[EvidenceRecord], query: str, limit: int = 8) -> list[EvidenceRecord]:
    terms = set(re.findall(r"[a-zA-Z_][\w-]{2,}", query.lower()))
    scored = []
    for record in records:
        words = set(re.findall(r"[a-zA-Z_][\w-]{2,}", record.content.lower()))
        scored.append((len(terms & words), record))
    return [record for score, record in sorted(scored, key=lambda item: (-item[0], item[1].id))[:limit] if score > 0]
