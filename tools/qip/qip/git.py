from __future__ import annotations

import re
import subprocess
from pathlib import Path

from .models import ChangeKind, ChangedFile, ChangedSymbol, ChangeSet


class GitError(RuntimeError):
    pass


def _run(repo: Path, *args: str) -> str:
    try:
        return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.PIPE).strip()
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise GitError(detail) from exc


def resolve(repo: str, base: str, head: str) -> tuple[str, str, str | None]:
    root = Path(repo)
    actual_head = _run(root, "rev-parse", head)
    if not base:
        base = _run(root, "rev-parse", f"{actual_head}^")
    else:
        base = _run(root, "rev-parse", base)
    try:
        merge = _run(root, "merge-base", base, actual_head)
    except GitError:
        merge = None
    return base, actual_head, merge


def _symbols(repo: Path, path: str, revision: str) -> list[ChangedSymbol]:
    try:
        source = _run(repo, "show", f"{revision}:{path}")
    except GitError:
        return []
    patterns = [
        (r"(?:def|async\s+def)\s+(\w+)", "function"),
        (r"(?:class|interface|type)\s+(\w+)", "type"),
        (r"(?:export\s+)?(?:const|function|class)\s+(\w+)", "export"),
    ]
    found: list[ChangedSymbol] = []
    for pattern, kind in patterns:
        for match in re.finditer(pattern, source):
            found.append(ChangedSymbol(file=path, name=match.group(1), kind=kind, line=source[: match.start()].count("\n") + 1))
    return found


def analyze(repo: str, base: str, head: str) -> ChangeSet:
    root = Path(repo)
    base, head, merge = resolve(repo, base, head)
    raw = _run(root, "diff", "--name-status", "-M", base, head)
    stats = {}
    try:
        for line in _run(root, "diff", "--numstat", base, head).splitlines():
            parts = line.split("\t")
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                stats[parts[2]] = (int(parts[0]), int(parts[1]))
    except GitError:
        pass
    files: list[ChangedFile] = []
    for line in raw.splitlines():
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("R") and len(parts) >= 3:
            old, path, kind = parts[1], parts[2], ChangeKind.renamed
        else:
            path = parts[1] if len(parts) > 1 else ""
            old, kind = None, {"A": ChangeKind.added, "M": ChangeKind.modified, "D": ChangeKind.deleted}.get(status[:1], ChangeKind.modified)
        additions, deletions = stats.get(path, (0, 0))
        classifications = classify(path)
        files.append(ChangedFile(path=path, old_path=old, kind=kind, additions=additions, deletions=deletions, symbols=_symbols(root, path, head), classifications=classifications))
    return ChangeSet(base=base, head=head, merge_base=merge, files=files, summary=f"{len(files)} changed file(s), {sum(f.additions for f in files)} additions, {sum(f.deletions for f in files)} deletions")


def classify(path: str) -> list[str]:
    rules = [("security", r"auth|security|permission|authorization|jwt|secret|idor"), ("database", r"alembic|migration|models|schema"), ("api", r"api|route|schema|contract|openapi"), ("dependency", r"package\.json|requirements|lock|pyproject"), ("worker", r"worker|queue|job"), ("test", r"test|spec"), ("configuration", r"\.ya?ml$|\.env|config"), ("frontend", r"apps/web|\.tsx?$|\.css$"), ("documentation", r"\.md$|docs/")]
    return [name for name, pattern in rules if re.search(pattern, path, re.I)] or ["application"]


def contract_findings(repo: str, base: str, head: str) -> list[str]:
    """Return deterministic API/schema change findings from the exact diff."""
    root = Path(repo)
    try:
        diff = _run(root, "diff", "--unified=0", base, head, "--")
    except GitError:
        return []
    findings: list[str] = []
    current = ""
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            match = re.search(r" b/(.+)$", line)
            current = match.group(1) if match else ""
        elif line.startswith(("+", "-")) and not line.startswith(("+++", "---")) and current:
            if re.search(r"^(packages/contracts/|apps/api/app/(schemas|api)/)|(^|/)openapi", current, re.I):
                findings.append(f"api_contract_change:{current}")
            if re.search(r"^(apps/api/alembic/versions/|apps/api/app/db/models/|packages/shared/python/.*/models/)", current, re.I):
                findings.append(f"database_schema_change:{current}")
    return sorted(set(findings))
