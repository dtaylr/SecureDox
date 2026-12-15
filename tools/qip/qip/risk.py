from __future__ import annotations

from .models import ChangeSet, DependencyGraph, RiskAssessment

WEIGHTS = {"business_criticality": .25, "dependency_blast_radius": .20, "coverage_gaps": .25, "change_complexity": .10, "historical_defect_exposure": .10, "security_data_sensitivity": .10}


def score(changes: ChangeSet, graph: DependencyGraph, gap_count: int, historical_defect_count: int = 0) -> RiskAssessment:
    paths = len(graph.impacted_components)
    security = any("security" in c.classifications or "database" in c.classifications for c in changes.files)
    business = 80 if any(any(x in f.path.lower() for x in ("api", "worker", "ocr", "auth", "security")) for f in changes.files) else 20
    dimensions = {"business_criticality": business, "dependency_blast_radius": min(100, paths * 12), "coverage_gaps": min(100, gap_count * 40), "change_complexity": min(100, len(changes.files) * 10 + sum(f.additions + f.deletions for f in changes.files) / 5), "historical_defect_exposure": min(100, historical_defect_count * 25), "security_data_sensitivity": 90 if security else 0}
    total = sum(dimensions[k] * WEIGHTS[k] for k in WEIGHTS)
    level = "critical" if total >= 75 else "high" if total >= 50 else "medium" if total >= 25 else "low"
    rationale = {k: f"{v:.1f}/100 based on deterministic repository evidence" for k, v in dimensions.items()}
    return RiskAssessment(score=round(total, 2), level=level, dimensions=dimensions, rationale=rationale, weights=WEIGHTS.copy(), contributions={k: round(dimensions[k] * WEIGHTS[k], 2) for k in WEIGHTS})
