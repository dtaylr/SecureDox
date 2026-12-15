from pathlib import Path

from qip.analysis import dependencies, discover_tests
from qip.retrieval import ingest
from qip.evidence import inspect_artifact
from qip.risk import score
from qip.models import ChangeSet, DependencyGraph


ROOT = Path(__file__).parents[3]


def test_typescript_transitive_imports_are_resolved():
    graph = dependencies(str(ROOT), ["apps/mcp-test-architect/src/activity.ts"])
    assert any(edge.target.endswith("activity") for edge in graph.edges)
    assert any(component.endswith("tools") for component in graph.impacted_components)


def test_test_discovery_emits_identifiers_not_source_fragments():
    graph = dependencies(str(ROOT), [])
    inventory, _ = discover_tests(str(ROOT), graph)
    assert inventory.identifiers
    assert all("\n" not in identifier and "    " not in identifier for identifier in inventory.identifiers)


def test_evidence_is_read_from_requested_revision_not_worktree():
    head = __import__("subprocess").check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    expected = __import__("subprocess").check_output(["git", "show", f"{head}:README.md"], cwd=ROOT, text=True)
    record = next(item for item in ingest(str(ROOT), head, ["README.md"]))
    assert record.source_revision == head
    assert record.content == expected[:20_000]


def test_xml_external_entity_is_rejected(tmp_path):
    artifact = tmp_path / "coverage.xml"
    artifact.write_text('<!DOCTYPE coverage [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><coverage line-rate="0.8">&xxe;</coverage>')
    assert inspect_artifact(artifact) == {"status": "invalid"}


def test_risk_contributions_reconcile_with_total():
    risk = score(ChangeSet(base="a", head="b"), DependencyGraph(), 0)
    assert round(sum(risk.contributions.values()), 2) == risk.score
