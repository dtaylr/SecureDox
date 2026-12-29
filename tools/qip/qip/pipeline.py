from __future__ import annotations

import json
import hashlib
from pathlib import Path

from .analysis import components, dependencies, discover_tests, neighbours
from .git import GitError, analyze, contract_findings, read_blobs
from .models import AnalysisRequest, EvidenceRecord, ReleaseAssessment
from .providers import MockProvider, UnavailableProvider
from .retrieval import ingest, related
from .risk import score
from .evidence import inspect_artifact


def _validate_provider_result(result, evidence: list[EvidenceRecord], tests: list[str], components: list[str]) -> None:
    evidence_ids = {item.id for item in evidence}
    test_ids = set(tests)
    component_names = set(components)
    for gap in result.gaps:
        if gap.component not in component_names:
            raise ValueError("provider returned an unknown component")
        if not set(gap.evidence_ids).issubset(evidence_ids):
            raise ValueError("provider returned an unknown evidence reference")
        if not set(gap.relevant_tests).issubset(test_ids):
            raise ValueError("provider returned an unknown test reference")


def run(request: AnalysisRequest, provider=None) -> ReleaseAssessment:
    try:
        changes = analyze(request.repo, request.base, request.head)
    except GitError:
        raise
    changed_paths = [f.path for f in changes.files]
    contract_changes = contract_findings(request.repo, changes.base, changes.head)
    graph = dependencies(request.repo, changed_paths, changes.head)
    impacted = components(graph, changed_paths)
    inventory, mappings = discover_tests(request.repo, graph, changes.head, request.test_patterns)
    evidence = ingest(request.repo, changes.head, request.evidence_paths)
    limitations = []
    runtime_coverage: dict[str, float] = {}
    runtime_results: dict[str, dict] = {}
    for artifact in request.runtime_artifacts:
        candidate = Path(request.repo, artifact)
        if candidate.resolve().is_relative_to(Path(request.repo).resolve()) and candidate.is_file():
            runtime_results[artifact] = inspect_artifact(candidate)
            if runtime_results[artifact]['status'] in {'invalid', 'unavailable'}:
                limitations.append(f'Runtime artifact invalid or unavailable: {artifact}')
                continue
            digest = hashlib.sha256(candidate.read_bytes()).hexdigest()[:12]
            evidence.append(EvidenceRecord(id=f"runtime:{digest}", kind="runtime", source_location=artifact, source_revision=changes.head, content=candidate.read_text(errors="ignore")[:20_000], provenance="runtime"))
            if 'coverage_percent' in runtime_results[artifact]:
                runtime_coverage[artifact] = runtime_results[artifact]['coverage_percent']
        else:
            runtime_results[artifact] = {'status': 'unavailable'}
            limitations.append(f"Runtime artifact unavailable: {artifact}")
    historical_count = 0
    if request.historical_defects_path:
        history = Path(request.repo, request.historical_defects_path)
        if history.is_file() and history.is_relative_to(Path(request.repo)):
            try:
                payload = json.loads(history.read_text())
                historical_count = len(payload if isinstance(payload, list) else payload.get("defects", []))
            except (OSError, ValueError, AttributeError):
                limitations.append("Historical defect evidence is malformed; dimension abstained.")
    selected = sorted({m.test_id for m in mappings})
    gaps = []
    ai_status = "disabled"
    if request.ai_enabled:
        provider = provider or MockProvider()
        try:
            context = evidence[:8]
            if request.retrieval_enabled:
                sources = read_blobs(Path(request.repo), changes.head, changed_paths)
                changed = [item for item in evidence if item.source_location in set(changed_paths)][:8]
                context = changed + related(evidence, {path: sources.get(path, "") for path in changed_paths}, near=neighbours(graph, changed_paths))
            result = provider.analyze([c.name for c in impacted], selected, context)
            # Only what the provider was shown can support its claims.
            _validate_provider_result(result, context, selected, [c.name for c in impacted])
            gaps = result.gaps; ai_status = result.status
            if result.status == "mock": limitations.append("Mock AI output is advisory and is not live model validation.")
        except Exception:
            ai_status = "unavailable"; limitations.append("AI analysis unavailable; deterministic analysis remains valid.")
    else:
        limitations.append("AI analysis disabled; coverage gaps are not model-assisted.")
    risk = score(changes, graph, len(gaps), historical_count)
    triggers = []
    if any("security" in f.classifications for f in changes.files): triggers.append("security_sensitive_change")
    if any("database" in f.classifications for f in changes.files): triggers.append("database_migration_risk")
    if graph.unresolved: triggers.append("unresolved_dependency")
    if any(item.startswith("api_contract_change") for item in contract_changes): triggers.append("api_contract_change")
    # Precedence is explicit: unavailable analysis is never a release signal;
    # critical deterministic risk is a hold; otherwise QIP remains advisory.
    recommendation = "analysis_unavailable" if ai_status == "unavailable" else "hold" if risk.level == "critical" else "release_with_advisories" if triggers or risk.level in {"medium", "high"} else "release"
    return ReleaseAssessment(base=changes.base, head=changes.head, config_version=request.config_version, change_set=changes, impacted_components=impacted, dependency_graph=graph, selected_tests=inventory.model_copy(update={"identifiers": selected}), test_mappings=mappings, evidence=evidence, coverage_gaps=gaps, risk=risk, policy_triggers=triggers, recommendation=recommendation, limitations=limitations, ai_status=ai_status, runtime_coverage=runtime_coverage, runtime_results=runtime_results, contract_findings=contract_changes)


def write_report(assessment: ReleaseAssessment, output_dir: str) -> Path:
    out = Path(output_dir); out.mkdir(parents=True, exist_ok=True)
    data = assessment.model_dump(mode="json")
    (out / "assessment.json").write_text(json.dumps(data, indent=2) + "\n")
    (out / "selected-tests.json").write_text(json.dumps(assessment.selected_tests.model_dump(mode="json"), indent=2) + "\n")
    (out / "evidence.json").write_text(json.dumps([e.model_dump(mode="json") for e in assessment.evidence], indent=2) + "\n")
    (out / "metrics.json").write_text(json.dumps({"changed_files": len(assessment.change_set.files), "impacted_components": len(assessment.impacted_components), "selected_tests": len(assessment.selected_tests.identifiers), "evidence_records": len(assessment.evidence), "risk_score": assessment.risk.score, "risk_dimensions": assessment.risk.dimensions, "risk_weights": assessment.risk.weights, "risk_contributions": assessment.risk.contributions, "note": "Advisory change score; security and release gate results are separate."}, indent=2) + "\n")
    lines = [f"# QIP Release Assessment", "", f"Recommendation: **{assessment.recommendation}**", f"Risk: **{assessment.risk.level} ({assessment.risk.score}/100)**", "", assessment.change_set.summary, "", "## Changed files"]
    lines.extend(f"- `{f.path}` ({f.kind.value})" for f in assessment.change_set.files)
    lines += ["", "## Selected tests"]
    lines.extend(f"- `{t}`" for t in assessment.selected_tests.identifiers) or lines.append("- None mapped")
    lines += ["", "## Policy triggers"] + [f"- {x}" for x in assessment.policy_triggers] + ["", "## Limitations"] + [f"- {x}" for x in assessment.limitations]
    lines += ["", "## Risk score calculation", "", "Advisory change score only; mandatory security and release gates are evaluated separately.", ""]
    lines.extend(f"- {key}: {assessment.risk.dimensions[key]:.1f}/100 × {assessment.risk.weights[key]:.2f} = {assessment.risk.contributions[key]:.2f} points" for key in assessment.risk.weights)
    (out / "assessment.md").write_text("\n".join(lines) + "\n")
    manifest = {}
    for path in sorted(out.iterdir()):
        if path.name != "artifact-manifest.json":
            manifest[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (out / "artifact-manifest.json").write_text(json.dumps({"schema_version": "1", "base": assessment.base, "head": assessment.head, "files": manifest}, indent=2) + "\n")
    return out
