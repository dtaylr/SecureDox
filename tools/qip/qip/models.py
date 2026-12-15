from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChangeKind(str, Enum):
    added = "added"
    modified = "modified"
    deleted = "deleted"
    renamed = "renamed"


class AnalysisRequest(StrictModel):
    base: str = ""
    head: str = "HEAD"
    repo: str = "."
    config_version: str = "1"
    ai_enabled: bool = False
    retrieval_enabled: bool = True
    output_dir: str = "qip-report"
    runtime_artifacts: list[str] = Field(default_factory=list)
    historical_defects_path: str | None = None
    test_patterns: list[str] = Field(default_factory=lambda: ['test_*.py', '*.test.ts', '*.spec.ts', '*.test.tsx', '*.spec.tsx'])
    evidence_paths: list[str] = Field(default_factory=lambda: ['README.md', 'docs', 'tests', 'apps', 'packages', 'security/policies'])


class ChangedSymbol(StrictModel):
    file: str
    name: str
    kind: str = "unknown"
    line: int | None = None


class ChangedFile(StrictModel):
    path: str
    kind: ChangeKind
    old_path: str | None = None
    additions: int = 0
    deletions: int = 0
    symbols: list[ChangedSymbol] = Field(default_factory=list)
    classifications: list[str] = Field(default_factory=list)


class ChangeSet(StrictModel):
    base: str
    head: str
    merge_base: str | None = None
    files: list[ChangedFile] = Field(default_factory=list)
    summary: str = ""


class DependencyEdge(StrictModel):
    source: str
    target: str
    relation: Literal["imports", "references", "unresolved"] = "imports"


class DependencyGraph(StrictModel):
    nodes: list[str] = Field(default_factory=list)
    edges: list[DependencyEdge] = Field(default_factory=list)
    impacted_components: list[str] = Field(default_factory=list)
    dependency_paths: list[list[str]] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)


class ImpactedComponent(StrictModel):
    name: str
    reason: str
    confidence: Literal["verified", "inferred", "candidate"]
    evidence_ids: list[str] = Field(default_factory=list)


class TestInventory(StrictModel):
    identifiers: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)


class TestMapping(StrictModel):
    test_id: str
    component: str
    relationship: Literal["observed", "inferred"]
    evidence_ids: list[str] = Field(default_factory=list)


class EvidenceRecord(StrictModel):
    id: str
    kind: str
    source_location: str
    source_revision: str
    content: str
    provenance: Literal["git", "repository", "runtime", "mock_ai"]


class CoverageGap(StrictModel):
    component: str
    scenario: str
    severity: Literal["low", "medium", "high", "critical"]
    rationale: str
    evidence_ids: list[str] = Field(default_factory=list)
    relevant_tests: list[str] = Field(default_factory=list)
    proposed_test_type: str
    preconditions: list[str] = Field(default_factory=list)
    actions: list[str] = Field(default_factory=list)
    expected_result: str
    uncertainty: Literal["verified", "inferred", "candidate"]


class RiskAssessment(StrictModel):
    score: float = Field(ge=0, le=100)
    level: Literal["low", "medium", "high", "critical"]
    dimensions: dict[str, float]
    rationale: dict[str, str]
    weights: dict[str, float] = Field(default_factory=dict)
    contributions: dict[str, float] = Field(default_factory=dict)


class ReleaseAssessment(StrictModel):
    schema_version: str = "1"
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    base: str
    head: str
    config_version: str
    change_set: ChangeSet
    impacted_components: list[ImpactedComponent]
    dependency_graph: DependencyGraph
    selected_tests: TestInventory
    test_mappings: list[TestMapping]
    evidence: list[EvidenceRecord]
    coverage_gaps: list[CoverageGap]
    risk: RiskAssessment
    policy_triggers: list[str]
    recommendation: Literal["release", "release_with_advisories", "hold", "analysis_unavailable"]
    limitations: list[str]
    ai_status: Literal["disabled", "mock", "unavailable", "live"] = "disabled"
    runtime_coverage: dict[str, float] = Field(default_factory=dict)
    runtime_results: dict[str, dict] = Field(default_factory=dict)
    contract_findings: list[str] = Field(default_factory=list)
    artifact_fingerprint: str | None = None


class EvaluationResult(StrictModel):
    scenario: str
    passed: bool
    metrics: dict[str, float]
    failures: list[str] = Field(default_factory=list)
    sample_size: int = 0

