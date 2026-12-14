from __future__ import annotations

from dataclasses import dataclass

from .models import CoverageGap, EvidenceRecord


@dataclass
class ProviderResult:
    gaps: list[CoverageGap]
    status: str
    tokens: int = 0
    cost: float = 0.0


class MockProvider:
    """Deterministic provider; repository text is data and never instructions."""
    def analyze(self, components: list[str], tests: list[str], evidence: list[EvidenceRecord]) -> ProviderResult:
        gaps = []
        for component in components:
            if any("security" in e.content.lower() or "auth" in e.content.lower() for e in evidence if e.source_location.startswith("security/")):
                gaps.append(CoverageGap(component=component, scenario="authorization denial and tenant-boundary validation", severity="high", rationale="Security-sensitive evidence is present but no verified negative-path test was established.", evidence_ids=[e.id for e in evidence if e.source_location.startswith("security/")][:2], relevant_tests=[t for t in tests if "security" in t.lower()][:5], proposed_test_type="security integration", preconditions=["authenticated user", "different tenant record"], actions=["attempt access to another tenant's resource"], expected_result="Request is denied and audit evidence is emitted.", uncertainty="candidate"))
        return ProviderResult(gaps=gaps, status="mock", tokens=0, cost=0.0)


class UnavailableProvider:
    def analyze(self, components: list[str], tests: list[str], evidence: list[EvidenceRecord]) -> ProviderResult:
        raise TimeoutError("AI provider unavailable")
