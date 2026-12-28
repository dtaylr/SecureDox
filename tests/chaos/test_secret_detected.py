"""Scenario secret-detected (docs/sre-runbooks/security/secret-detected-in-ci.md).

A throwaway token is scanned with the repository's gitleaks policy and must be
flagged; a clean line is the control. The token is random and generated at
run time, so it never exists in the source tree. Content goes in on stdin and
the report comes back on stdout, so no files or bind mounts are involved (a
bind mount of a macOS temp dir reaches Docker Desktop empty, which made the
control pass without scanning anything). --redact blanks the Secret field but
not Match, so the report is parsed and never printed.

Uses the gitleaks binary when it is on PATH, otherwise the pinned container
image (the merge gate's runner has docker but not gitleaks).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import string
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.chaos.stack import ROOT, run_node

#: Keep in step with GITLEAKS_VERSION in security-gates.yml and release-gates.yml.
GITLEAKS_IMAGE = "ghcr.io/gitleaks/gitleaks:v8.30.1"
CONFIG = ROOT / "security/gitleaks/gitleaks.toml"


def _scan(content: str, report_format: str = "json") -> tuple[int, str]:
    """Scan `content`; return gitleaks' exit code and its report."""
    if binary := shutil.which("gitleaks"):
        runner = [binary]
    elif shutil.which("docker"):
        runner = ["docker", "run", "--rm", "-i", "-e", "GITLEAKS_CONFIG_TOML", GITLEAKS_IMAGE]
    else:
        pytest.skip("neither gitleaks nor docker is installed")
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            *runner,
            "stdin",
            "--redact",
            "--no-banner",
            "--log-level",
            "error",
            "--report-format",
            report_format,
            "--report-path",
            "-",
        ],
        input=content,
        env={**os.environ, "GITLEAKS_CONFIG_TOML": CONFIG.read_text()},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode in (0, 1), result.stderr[-2000:]
    return result.returncode, result.stdout


def _throwaway_token(length: int = 40, alphabet: str = string.ascii_letters + string.digits) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(length))


def test_secret_scanner_flags_a_planted_token() -> None:
    code, report = _scan('API_TIMEOUT_SECONDS = "30"\n')
    assert (code, json.loads(report)) == (0, [])

    # The first two come from our own rules, the rest from gitleaks' built-in
    # ones, so losing either set fails here.
    base32 = string.ascii_uppercase + "234567"
    planted = {
        "securedox-api-key-assignment": f'api_key = "{_throwaway_token()}"\n',
        "securedox-private-key-header": "-----BEGIN RSA " + "PRIVATE KEY-----\n",
        "github-pat": f'value = "ghp_{_throwaway_token(36)}"\n',
        "aws-access-token": f'value = "AKIA{_throwaway_token(16, base32)}"\n',
        "stripe-access-token": f'value = "sk_live_{_throwaway_token(24)}"\n',
    }
    for rule, line in planted.items():
        code, report = _scan(line)
        findings: list[dict[str, Any]] = json.loads(report)
        assert code == 1, f"{rule} missed its planted secret"
        assert rule in [f["RuleID"] for f in findings]
        assert all(f["Secret"] == "REDACTED" for f in findings)


@pytest.mark.parametrize(("planted", "expected"), [(False, 0), (True, 1)])
def test_release_scorecard_counts_the_finding_as_a_security_failure(
    empty_checkout: Path, planted: bool, expected: int
) -> None:
    # The SecretDetectedInCi alert reads release_gate_failures_total{gate="security"},
    # which the scorecard writes from the gitleaks SARIF report.
    # A GitHub token matches exactly one rule, so it counts as one finding.
    line = f'value = "ghp_{_throwaway_token(36)}"\n' if planted else 'TIMEOUT = "30"\n'
    _, sarif = _scan(line, report_format="sarif")
    (empty_checkout / "reports/gitleaks.sarif").write_text(sarif)

    result = run_node(str(ROOT / "scripts/release-readiness.ts"), "--no-fail", cwd=empty_checkout)
    assert result.returncode == 0, result.stderr[-2000:]
    readiness = json.loads((empty_checkout / "reports/release-readiness.json").read_text())

    assert readiness["security"]["secrets_found"] == expected
    secret_blockers = [b for b in readiness["blockers"] if "secret finding" in b]
    assert len(secret_blockers) == expected, readiness["blockers"]
    prom = (empty_checkout / "reports/release-readiness.prom").read_text()
    assert re.search(r'^release_gate_failures_total\{gate="security"\} [1-9]', prom, re.M), prom
