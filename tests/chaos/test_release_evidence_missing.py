"""Scenario release-evidence-missing (docs/sre-runbooks/release-gate-failure.md).

Both release gates run in an empty working directory, so every test report
they read is absent. Missing evidence must block a release, never pass it.
Needs no stack: only node and the repository's node_modules.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from tests.chaos.stack import ROOT, run_node


def test_tier_gate_blocks_release_without_evidence(empty_checkout: Path) -> None:
    result = run_node(
        str(ROOT / "scripts/gates/tier-gate.ts"),
        "evaluate",
        "--all",
        "--root",
        ".",
        "--output",
        "reports/release-tier-policy.json",
        cwd=empty_checkout,
    )

    assert result.returncode == 1, result.stdout[-2000:] + result.stderr[-2000:]
    report = json.loads((empty_checkout / "reports/release-tier-policy.json").read_text())
    assert report["decision"] == "BLOCK"
    p0 = {area["name"]: area for area in report["areas"] if area["tier"] == "P0"}
    # P0 areas proven by test reports must be missing and blocking. The
    # required_check areas are delegated to branch protection, so they pass.
    for name in ("authentication", "tenant_isolation", "critical_path_intake", "audit_integrity"):
        assert p0[name]["status"] == "missing", p0[name]
        assert p0[name]["result"] == "block", p0[name]


def test_release_scorecard_is_no_go_without_evidence(empty_checkout: Path) -> None:
    result = run_node(str(ROOT / "scripts/release-readiness.ts"), "--no-fail", cwd=empty_checkout)

    assert result.returncode == 0, result.stderr[-2000:]
    readiness = json.loads((empty_checkout / "reports/release-readiness.json").read_text())
    assert readiness["release_decision"] == "NO-GO"
    assert readiness["blockers"]

    # The Prometheus evidence the ReleaseGateFailure alert reads.
    prom = (empty_checkout / "reports/release-readiness.prom").read_text()
    assert re.search(r"^release_readiness_decision 0$", prom, re.M), prom
    failures = re.findall(r'^release_gate_failures_total\{gate="[^"]+"\} (\d+)$', prom, re.M)
    assert failures and sum(map(int, failures)) > 0, prom
    # The other two signals the runbook names are written alongside.
    assert re.search(r"^critical_path_pass_rate 0$", prom, re.M), prom
    assert re.search(r"^test_flake_rate \S+$", prom, re.M), prom
