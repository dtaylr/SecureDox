"""Duration-balanced sharding: `pytest <paths> --shard 1/3`.

Files are dealt out longest first, each to the shard with the least work so
far, using the times recorded in tests/testops/durations.json. Splitting by
file count would put two slow files on one shard and leave another idle.

A file is never split, because module fixtures are shared inside it. A file
with no recorded time counts as the median, so a new file still runs. Every
shard computes the same plan from the same collection, so together the shards
run each file exactly once.

Refresh the times from JUnit reports of a full run:

    python -m tests.testops.sharding record reports/junit-*.xml
"""

from __future__ import annotations

import json
import re
import statistics
import sys

# The reports are written by our own pytest runs, not taken from outside.
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DURATIONS = Path(__file__).with_name("durations.json")


def plan(files: Iterable[str], durations: Mapping[str, float], shards: int) -> list[list[str]]:
    names = sorted(set(files))
    default = statistics.median(durations.values()) if durations else 1.0
    cost = {name: durations.get(name, default) for name in names}
    result: list[list[str]] = [[] for _ in range(shards)]
    load = [0.0] * shards
    for name in sorted(names, key=lambda item: (-cost[item], item)):
        # File count breaks ties, so zero-cost files spread out too.
        target = min(range(shards), key=lambda index: (load[index], len(result[index]), index))
        result[target].append(name)
        load[target] += cost[name]
    return result


def load_durations() -> dict[str, float]:
    return json.loads(DURATIONS.read_text()) if DURATIONS.exists() else {}


def parse_shard(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"([1-9]\d*)/([1-9]\d*)", text)
    if match is None or int(match[1]) > int(match[2]):
        raise pytest.UsageError(f"--shard must look like 1/3 (shard 1 of 3), not {text!r}")
    return int(match[1]), int(match[2])


# --- pytest hooks, called from tests/conftest.py -------------------------------


def add_option(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        metavar="I/N",
        help="run shard I of N, balanced by the times in tests/testops/durations.json",
    )


def validate_option(config: pytest.Config) -> None:
    if text := config.getoption("--shard", default=None):
        parse_shard(text)


def select(config: pytest.Config, items: list[pytest.Item]) -> None:
    text = config.getoption("--shard", default=None)
    if not text:
        return
    index, shards = parse_shard(text)
    file_of = {item: item.path.relative_to(ROOT).as_posix() for item in items}
    durations = load_durations()
    shard_files = plan(file_of.values(), durations, shards)
    if not all(shard_files):
        # An empty shard is a wasted runner and would report nothing.
        raise pytest.UsageError(
            f"--shard {text}: only {len(set(file_of.values()))} test file(s) to split"
        )
    mine = set(shard_files[index - 1])
    config.hook.pytest_deselected(items=[item for item in items if file_of[item] not in mine])
    items[:] = [item for item in items if file_of[item] in mine]


# --- recording -----------------------------------------------------------------


def read_junit(path: Path) -> dict[str, float]:
    """Seconds per test file. Skipped and unfinished tests say nothing about time."""
    totals: dict[str, float] = defaultdict(float)
    incomplete: set[str] = set()
    for case in ET.parse(path).getroot().iter("testcase"):  # noqa: S314
        parts = case.get("classname", "").split(".")
        # A test class adds its name after the module: tests.api.test_x.TestY.
        for end in range(len(parts), 0, -1):
            file = "/".join(parts[:end]) + ".py"
            if (ROOT / file).is_file():
                break
        else:
            continue
        if any(case.find(tag) is not None for tag in ("skipped", "failure", "error")):
            incomplete.add(file)
        totals[file] += float(case.get("time", 0))
    return {file: seconds for file, seconds in totals.items() if file not in incomplete}


def record(reports: list[Path]) -> dict[str, float]:
    durations = load_durations()
    for report in reports:
        durations.update(read_junit(report))
    kept = {
        file: round(seconds, 2)
        for file, seconds in sorted(durations.items())
        if (ROOT / file).is_file()
    }
    DURATIONS.write_text(json.dumps(kept, indent=2) + "\n")
    return kept


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "record":
        sys.exit("usage: python -m tests.testops.sharding record reports/junit-*.xml")
    recorded = record([Path(name) for name in sys.argv[2:]])
    print(f"{DURATIONS.relative_to(ROOT)}: {len(recorded)} file(s)")
