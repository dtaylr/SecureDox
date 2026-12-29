"""Sharding, quarantine and tenant names (tests/testops), checked without a stack."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.helpers.tenant_factory import tenant_slug
from tests.testops import quarantine, sharding

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 28)
UNLISTED = "tests/api/test_document_boundaries.py::test_patch_document_review_validates_payload"
P0 = "tests/api/test_document_boundaries.py::test_get_document_enforces_ownership"
P1 = "tests/ocr/test_ocr_validation.py::test_clean_document_extracts_required_fields"
P2 = "tests/chaos/test_worker_crash.py::test_job_in_flight_survives_a_worker_kill"


# --- sharding ------------------------------------------------------------------


def test_shards_run_every_file_exactly_once() -> None:
    files = [f"tests/f{index}.py" for index in range(11)]
    shards = sharding.plan(files, {"tests/f0.py": 50.0}, 3)

    assert sorted(name for shard in shards for name in shard) == sorted(files)


def test_shards_are_balanced_by_time_not_by_file_count() -> None:
    durations = {"slow.py": 90.0, "a.py": 30.0, "b.py": 30.0, "c.py": 30.0}

    assert sharding.plan(durations, durations, 2) == [["slow.py"], ["a.py", "b.py", "c.py"]]


def test_the_plan_does_not_depend_on_collection_order() -> None:
    durations = {"a.py": 3.0, "b.py": 3.0, "c.py": 2.0}

    assert sharding.plan(["c.py", "a.py", "b.py", "new.py"], durations, 2) == sharding.plan(
        ["new.py", "b.py", "a.py", "c.py"], durations, 2
    )


@pytest.mark.parametrize("text", ["0/3", "4/3", "1", "1/0", "a/b", "1/3x"])
def test_a_malformed_shard_is_refused(text: str) -> None:
    with pytest.raises(pytest.UsageError):
        sharding.parse_shard(text)


def test_recorded_times_belong_to_files_that_exist() -> None:
    stale = [name for name in sharding.load_durations() if not (ROOT / name).is_file()]

    assert not stale, "rename or remove these in tests/testops/durations.json"


def test_only_complete_files_are_recorded(tmp_path: Path) -> None:
    report = tmp_path / "junit.xml"
    report.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="tests.db.test_outbox" name="a" time="1.5"/>'
        '<testcase classname="tests.db.test_outbox" name="b" time="0.5"/>'
        '<testcase classname="tests.db.test_document_records" name="c" time="9"><skipped/></testcase>'
        "</testsuite></testsuites>"
    )

    assert sharding.read_junit(report) == {"tests/db/test_outbox.py": 2.0}


def _shard_report(path: Path, *names: str) -> Path:
    cases = "".join(f'<testcase classname="tests.chaos.x" name="{name}"/>' for name in names)
    path.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>")
    return path


def _merge(*arguments: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, "tests/testops/merge_junit.py", *map(str, arguments)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_shard_reports_are_joined_and_a_missing_one_is_reported(tmp_path: Path) -> None:
    one = _shard_report(tmp_path / "1.xml", "a", "b")
    two = _shard_report(tmp_path / "2.xml", "c")
    output = tmp_path / "joined.xml"

    result = _merge("--expect", 3, "--output", output, one, two, tmp_path / "*/3.xml")

    assert result.returncode == 0
    assert "2 of 3 shard reports" in result.stdout
    assert re.findall(r' name="(\w)"', output.read_text()) == ["a", "b", "c"]


def test_no_shard_report_writes_nothing_and_an_overlap_is_an_error(tmp_path: Path) -> None:
    output = tmp_path / "joined.xml"
    assert _merge("--expect", 3, "--output", output).returncode == 0
    assert not output.exists()

    one = _shard_report(tmp_path / "1.xml", "a")
    two = _shard_report(tmp_path / "2.xml", "a")
    result = _merge("--expect", 2, "--output", output, one, two)

    assert result.returncode == 1
    assert "more than one shard" in result.stdout
    assert not output.exists()


ENTITY_BOMB = (
    '<!DOCTYPE x [<!ENTITY a "aaaaaaaaaa">'
    + "".join(
        f'<!ENTITY {new} "{f"&{old};" * 10}">'
        for old, new in zip("abcdefgh", "bcdefghi", strict=False)
    )
    + ']><testsuites><testsuite name="&i;"/></testsuites>'
)
EXTERNAL_ENTITY = (
    '<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/hosts">]>'
    "<testsuites><testsuite>&a;</testsuite></testsuites>"
)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("text", [ENTITY_BOMB, EXTERNAL_ENTITY], ids=["bomb", "external"])
def test_a_hostile_report_is_refused(tmp_path: Path, text: str, encoding: str) -> None:
    report = tmp_path / "1.xml"
    report.write_bytes(text.encode(encoding))
    output = tmp_path / "joined.xml"

    result = _merge("--expect", 1, "--output", output, report)

    assert result.returncode == 1
    assert "must not have a DOCTYPE" in result.stdout
    assert not output.exists()
    with pytest.raises(ValueError, match="DOCTYPE"):
        sharding.read_junit(report)


def test_real_shards_split_a_real_suite() -> None:
    """Through pytest itself: the option, the hook and the plan together."""

    def collect(*extra: str) -> list[str]:
        result = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/db",
                "tests/api",
                "--collect-only",
                "-q",
                *extra,
            ],
            cwd=ROOT,
            env={**os.environ, "PYTEST_ADDOPTS": ""},
            capture_output=True,
            text=True,
            check=True,
        )
        return [line for line in result.stdout.splitlines() if line.startswith("tests/")]

    first, second = collect("--shard", "1/2"), collect("--shard", "2/2")

    assert first
    assert second
    assert sorted(first + second) == sorted(collect())


# --- quarantine ----------------------------------------------------------------


def _verdict(on: date = TODAY, **changes: Any) -> quarantine.Verdict:
    entry = {
        "test": UNLISTED,
        "reason": "polls too early",
        "owner": "qa",
        "issue": "https://example.test/1",
        "opened": TODAY.isoformat(),
        **changes,
    }
    registry = {**quarantine.load(), "entries": [entry]}
    return quarantine.judge(registry, quarantine.risk_areas(), on)[0]


def test_the_quarantine_list_has_no_invalid_or_overdue_entry() -> None:
    """Goes red when a deadline passes: fix the test, then remove its entry."""
    verdicts = quarantine.judge(quarantine.load(), quarantine.risk_areas(), quarantine.today())

    assert not [f"{item.test}: {item.problem}" for item in verdicts if not item.active]


@pytest.mark.parametrize(("test", "days"), [(UNLISTED, 7), (P2, 14)])
def test_the_deadline_follows_from_the_tier(test: str, days: int) -> None:
    last_day = TODAY + timedelta(days=days)

    assert _verdict(test=test).due == last_day
    assert _verdict(test=test, on=last_day).active
    overdue = _verdict(test=test, on=last_day + timedelta(days=1))
    assert overdue.problem == f"overdue since {last_day.isoformat()}"


@pytest.mark.parametrize(("test", "tier"), [(P0, "P0"), (P1, "P1")])
def test_a_test_that_blocks_a_merge_cannot_be_quarantined(test: str, tier: str) -> None:
    assert _verdict(test=test).problem == f"proves a {tier} area, so it cannot be quarantined"


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"owner": " "}, "missing owner"),
        ({"issue": "ask Sam"}, "issue must be an https link"),
        ({"opened": "2027-06-01"}, "opened is in the future"),
        ({"opened": "last week"}, "opened must be a date"),
        ({"test": "tests/api"}, "test must be"),
        ({"test": "apps/api/tests/test_config.py::test_x"}, "test must be"),
        ({"test": "tests/api/test_gone.py::test_x"}, "test must be"),
    ],
)
def test_an_incomplete_entry_excuses_nothing(changes: dict[str, str], problem: str) -> None:
    verdict = _verdict(**changes)

    assert not verdict.active
    assert problem in str(verdict.problem)


def test_the_number_of_quarantined_tests_is_limited() -> None:
    entry = {
        "reason": "r",
        "owner": "qa",
        "issue": "https://example.test/1",
        "opened": TODAY.isoformat(),
    }
    entries = [{**entry, "test": f"{UNLISTED}[{index}]"} for index in range(3)]
    registry = {**quarantine.load(), "max_active": 2, "entries": entries}

    verdicts = quarantine.judge(registry, quarantine.risk_areas(), TODAY)

    assert [item.active for item in verdicts] == [True, True, False]


@pytest.mark.parametrize(
    ("opened_days_ago", "outcome"), [(0, {"xfailed": 1}), (8, {"failed": 1, "warnings": 1})]
)
def test_an_entry_excuses_a_failure_only_until_its_deadline(
    run_one_failing_test: Any, opened_days_ago: int, outcome: dict[str, int]
) -> None:
    """Through pytest itself: the same failing test, before and after the deadline."""
    opened = quarantine.today() - timedelta(days=opened_days_ago)

    assert run_one_failing_test(opened) == outcome


@pytest.fixture
def run_one_failing_test(tmp_path: Path) -> Any:
    """Run one failing test under the real hook, with a registry of its own."""
    program = """
import json, sys
from pathlib import Path
import pytest
from tests.testops import quarantine

tmp, opened = Path(sys.argv[1]), sys.argv[2]
(tmp / "tests").mkdir()
(tmp / "tests/test_sample.py").write_text("def test_fails():\\n    assert 1 == 2\\n")
quarantine.ROOT = tmp
quarantine.STATUS_REPORT = tmp / "reports/quarantine.json"
registry = {
    "sla_days": {"unlisted": 7}, "max_active": 1,
    "entries": [{"test": "tests/test_sample.py::test_fails", "reason": "r", "owner": "qa",
                 "issue": "https://example.test/1", "opened": opened}],
}
quarantine.load = lambda: registry

class Plugin:
    def pytest_collection_modifyitems(self, config, items):
        quarantine.apply(config, items)

    def pytest_terminal_summary(self, terminalreporter):
        stats = terminalreporter.stats
        wanted = ("passed", "failed", "xfailed", "warnings")
        print("RESULT" + json.dumps({k: len(stats[k]) for k in wanted if stats.get(k)}))

pytest.main(["-q", "--rootdir", str(tmp), "-c", "/dev/null", str(tmp / "tests")], [Plugin()])
"""

    def run(opened: date) -> dict[str, int]:
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-c", program, str(tmp_path), opened.isoformat()],
            cwd=ROOT,
            env={**os.environ, "PYTEST_ADDOPTS": "", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        match = re.search(r"RESULT(\{.*\})", result.stdout)
        assert match, result.stdout + result.stderr

        return dict(json.loads(match[1]))

    return run


# --- tenants -------------------------------------------------------------------


def test_a_tenant_id_fits_the_schema_and_names_its_test() -> None:
    slug = tenant_slug("test_Other_tenant[PATCH-/fields-body2]" + "x" * 80, "0123456789ab")

    assert slug == slug.lower()
    assert len(slug) <= 64
    assert slug.startswith("test-test-other-tenant-patch-fields-body2")
    assert re.fullmatch(r"[a-z0-9-]+", slug)
