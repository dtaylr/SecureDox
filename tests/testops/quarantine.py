"""Quarantine with a deadline: tests/testops/quarantine.json.

A quarantined test still runs, but its failure does not fail the suite. Each
entry needs an owner, an issue, a reason and the date it was opened, and the
deadline follows from the test's tier:

    {
      "test": "tests/chaos/test_worker_crash.py::test_name",
      "reason": "what is unstable, and what was tried",
      "owner": "platform-sre",
      "issue": "https://github.com/dtaylr/SecureDox/issues/0",
      "opened": "2026-12-28"
    }

The deadline enforces itself. After it, the entry stops excusing the test, so
its failures count again, and tests/architecture/test_test_operations.py fails
until the entry is removed.

Quarantine cannot hide a release risk. A test that proves a P0 or P1 area is
refused: P0 has to be fixed, and P1 has its own reviewed route
(security/policies/waivers.yml). Only pytest suites under tests/ take part;
unit tests have no stack to be unstable against, so they are fixed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = Path(__file__).with_name("quarantine.json")
# The risk model as plain JSON. `yarn gate:freeze check` keeps it in step with
# security/policies/risk-model.yml, and reading it needs no YAML library.
RISK_SNAPSHOT = ROOT / "security/policies/gate-freeze.json"
STATUS_REPORT = ROOT / "reports/quarantine.json"
REQUIRED = ("test", "reason", "owner", "issue", "opened")


@dataclass(frozen=True)
class Verdict:
    test: str
    owner: str
    issue: str
    tier: str
    due: date | None
    days_left: int | None
    problem: str | None

    @property
    def active(self) -> bool:
        return self.problem is None


def today() -> date:
    return datetime.now(UTC).date()


def load(path: Path = REGISTRY) -> dict[str, Any]:
    return dict(json.loads(path.read_text()))


def risk_areas() -> dict[str, Any]:
    return dict(json.loads(RISK_SNAPSHOT.read_text())["snapshot"]["areas"])


def tier_of(test: str, areas: dict[str, Any]) -> str:
    """Strictest tier whose evidence names this test, else "unlisted".

    Matches the way the gate does: a selector is a substring of
    `classname.name`, the test's dotted path.
    """
    dotted = test.replace(".py::", ".").replace("::", ".").replace("/", ".")
    tiers = [
        str(area["tier"])
        for area in areas.values()
        for evidence in area["evidence"]
        if " :: test " in evidence and evidence.split(" :: test ", 1)[1] in dotted
    ]
    return min(tiers, default="unlisted")


def judge(registry: dict[str, Any], areas: dict[str, Any], on: date) -> list[Verdict]:
    verdicts = [_judge_one(entry, registry["sla_days"], areas, on) for entry in registry["entries"]]
    seen: set[str] = set()
    active = 0
    result: list[Verdict] = []
    for verdict in verdicts:
        problem = verdict.problem
        if problem is None and verdict.test in seen:
            problem = "listed twice"
        seen.add(verdict.test)
        if problem is None:
            active += 1
            if active > registry["max_active"]:
                problem = f"over the limit of {registry['max_active']} quarantined tests"
        result.append(Verdict(**{**_fields(verdict), "problem": problem}))
    return result


def _fields(verdict: Verdict) -> dict[str, Any]:
    return {name: getattr(verdict, name) for name in Verdict.__dataclass_fields__}


def _judge_one(
    entry: dict[str, Any], sla_days: dict[str, int], areas: dict[str, Any], on: date
) -> Verdict:
    test = str(entry.get("test", ""))
    tier = tier_of(test, areas)
    due: date | None = None
    problem: str | None = None

    missing = [name for name in REQUIRED if not str(entry.get(name, "")).strip()]
    file, _, name = test.partition("::")
    if missing:
        problem = f"missing {', '.join(missing)}"
    elif not name or not file.startswith("tests/") or not (ROOT / file).is_file():
        problem = "test must be tests/<file>.py::<test name>, in a file that exists"
    elif not str(entry["issue"]).startswith("https://"):
        problem = "issue must be an https link"
    elif tier not in sla_days:
        problem = f"proves a {tier} area, so it cannot be quarantined"
    else:
        try:
            opened = date.fromisoformat(str(entry["opened"]))
        except ValueError:
            problem = "opened must be a date (YYYY-MM-DD)"
        else:
            due = opened + timedelta(days=sla_days[tier])
            if opened > on:
                problem = "opened is in the future"
            elif on > due:
                problem = f"overdue since {due.isoformat()}"
    return Verdict(
        test=test,
        owner=str(entry.get("owner", "")),
        issue=str(entry.get("issue", "")),
        tier=tier,
        due=due,
        days_left=None if due is None else (due - on).days,
        problem=problem,
    )


def apply(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Excuse the tests with a valid entry; say why any other entry is ignored."""
    verdicts = judge(load(), risk_areas(), today())
    _write_status(verdicts)
    for verdict in verdicts:
        if not verdict.active:
            config.issue_config_time_warning(
                pytest.PytestWarning(f"quarantine ignored for {verdict.test}: {verdict.problem}"),
                stacklevel=2,
            )
            continue
        for item in items:
            # An entry covers every parameter set of its test.
            node = item.nodeid
            if node == verdict.test or node.startswith(f"{verdict.test}["):
                item.add_marker(
                    pytest.mark.xfail(
                        reason=f"quarantined until {verdict.due}, {verdict.owner}: {verdict.issue}",
                        strict=False,
                    )
                )


def _write_status(verdicts: list[Verdict]) -> None:
    """For the run dashboard."""
    STATUS_REPORT.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {**_fields(verdict), "due": verdict.due.isoformat() if verdict.due else None}
        for verdict in verdicts
    ]
    STATUS_REPORT.write_text(json.dumps({"entries": rows}, indent=2) + "\n")
