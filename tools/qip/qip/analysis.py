from __future__ import annotations

import re
import os
import posixpath
import subprocess
from collections import defaultdict, deque
from pathlib import Path

from .models import DependencyEdge, DependencyGraph, EvidenceRecord, ImpactedComponent, TestInventory, TestMapping


IMPORT = re.compile(
    r"(?:\bfrom\s*[\"']([^\"']+)[\"']|\bimport\s*[\"']([^\"']+)[\"']|\brequire\(\s*[\"']([^\"']+)[\"']\s*\)|\bimport\s*\(\s*[\"']([^\"']+)[\"']\s*\)|\bfrom\s+([A-Za-z_][\w.]*)\s+import|\bimport\s+([A-Za-z_][\w.]*))"
)

SKIP_DIRS = {".git", ".venv", ".qip-venv", "node_modules", "dist", "build", ".pytest_cache", "__pycache__", ".mypy_cache"}


def _files(root: Path, revision: str | None = None):
    if revision:
        try:
            names = subprocess.check_output(
                ["git", "ls-tree", "-r", "--name-only", revision],
                cwd=root, text=True, stderr=subprocess.PIPE,
            ).splitlines()
            for name in names:
                path = Path(name)
                if path.suffix in {".py", ".ts", ".tsx", ".js", ".jsx"}:
                    yield root / path
            return
        except (subprocess.CalledProcessError, FileNotFoundError):
            return
    for current, dirs, names in os.walk(root):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
        for name in names:
            yield Path(current) / name


def _module(path: str) -> str:
    return path.replace("\\", "/").rsplit(".", 1)[0]


def _resolve_import(source_path: str, target: str, modules: dict[str, str]) -> str | None:
    """Resolve the common Python/TS import forms without pretending this is a compiler."""
    source_dir = Path(source_path).parent.as_posix()
    candidates: list[str] = []
    if target.startswith("."):
        candidates.append(Path(source_dir, target).as_posix())
    elif target.startswith("@/"):
        candidates.append(target[2:])
    else:
        candidates.append(target.replace(".", "/"))
        candidates.append(target)
    for candidate in candidates:
        candidate = posixpath.normpath(candidate)
        stem = candidate.rsplit(".", 1)[0] if candidate.rsplit("/", 1)[-1].count(".") else candidate
        for suffix in ("", ".py", ".ts", ".tsx", ".js", ".jsx"):
            module = stem + suffix
            if module in modules:
                return modules[module]
        for module, path in modules.items():
            if module.endswith("/" + stem) or module == stem:
                return path
    return None


def _read(path: Path, root: Path, revision: str | None) -> str:
    if revision:
        rel = path.relative_to(root).as_posix()
        try:
            return subprocess.check_output(["git", "show", f"{revision}:{rel}"], cwd=root, text=True, stderr=subprocess.PIPE)
        except (subprocess.CalledProcessError, FileNotFoundError):
            return ""
    return path.read_text(errors="ignore")


def dependencies(repo: str, changed: list[str], revision: str | None = None) -> DependencyGraph:
    root = Path(repo)
    files = list(_files(root, revision))
    modules = {_module(str(p.relative_to(root))): str(p.relative_to(root)) for p in files}
    edges: list[DependencyEdge] = []
    unresolved: list[str] = []
    reverse: dict[str, set[str]] = defaultdict(set)
    for path in files:
        rel = str(path.relative_to(root)).replace("\\", "/")
        text = _read(path, root, revision)
        source = _module(rel)
        for groups in IMPORT.findall(text):
            target = next(value for value in groups if value)
            resolved = _resolve_import(rel, target, modules)
            if resolved:
                target_module = _module(resolved)
                edges.append(DependencyEdge(source=source, target=target_module))
                reverse[target_module].add(source)
            elif target.startswith(".") or target.startswith("@/"):
                unresolved.append(f"{rel} -> {target}")
    changed_modules = {_module(p) for p in changed}
    impacted = set(changed_modules)
    paths: list[list[str]] = []
    queue = deque((node, [node]) for node in changed_modules)
    seen = set(changed_modules)
    while queue:
        node, path = queue.popleft()
        for consumer in sorted(reverse.get(node, ())):
            new_path = path + [consumer]
            paths.append(new_path)
            if consumer not in seen:
                seen.add(consumer); impacted.add(consumer); queue.append((consumer, new_path))
    return DependencyGraph(nodes=sorted(modules), edges=edges, impacted_components=sorted(impacted), dependency_paths=paths[:100], unresolved=sorted(set(unresolved)))


def discover_tests(repo: str, graph: DependencyGraph, revision: str | None = None) -> tuple[TestInventory, list[TestMapping]]:
    root = Path(repo)
    test_files = [p for p in _files(root, revision) if p.name.startswith("test_") or p.name.endswith((".test.ts", ".spec.ts", ".test.tsx", ".spec.tsx"))]
    identifiers: list[str] = []
    mappings: list[TestMapping] = []
    impacted = set(graph.impacted_components)
    for path in test_files:
        rel = str(path.relative_to(root)).replace("\\", "/")
        text = _read(path, root, revision)
        names = re.findall(r"\bdef\s+(test\w*)\s*\(", text)
        names += re.findall(r"\b(?:it|test|describe)\s*\(\s*[\"']([^\"']+)[\"']", text)
        names = names or [path.stem]
        for name in names:
            test_id = f"{rel}::{name}"; identifiers.append(test_id)
            related = [component for component in impacted if component.split("/")[-1] in text or component.rsplit("/", 1)[-1] in text]
            if related:
                for component in related:
                    mappings.append(TestMapping(test_id=test_id, component=component, relationship="observed", evidence_ids=[f"test:{rel}"]))
            elif any(part in rel for part in ("api", "security", "db", "ocr", "e2e")):
                mappings.append(TestMapping(test_id=test_id, component="/".join(rel.split("/")[:2]), relationship="inferred", evidence_ids=[f"test:{rel}"]))
    selected = sorted({m.test_id for m in mappings})
    return TestInventory(identifiers=sorted(identifiers), files=sorted(str(p.relative_to(root)) for p in test_files)), mappings


def components(graph: DependencyGraph, changes: list[str]) -> list[ImpactedComponent]:
    result = []
    changed = {_module_path(p) for p in changes}
    for node in graph.impacted_components:
        verified = node in changed
        result.append(ImpactedComponent(name=node, reason="changed directly" if verified else "reverse dependency path", confidence="verified" if verified else "inferred", evidence_ids=[f"dependency:{node}"]))
    return result


def _module_path(path: str) -> str:
    return path.rsplit(".", 1)[0]
