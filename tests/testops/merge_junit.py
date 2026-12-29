"""Join the JUnit reports of parallel shards into the one report the gates read.

    python3 tests/testops/merge_junit.py --expect 3 --output reports/junit-chaos.xml \
        shards/*/junit-chaos.xml

Standard library only, so the job that decides needs no Python packages.

A missing shard is a warning, not a pass: its tests are absent from the joined
report, so the tier policy reads them as missing evidence. With no report at
all nothing is written, for the same reason.
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


class _NoDoctype(ET.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ValueError("a test report must not have a DOCTYPE")


def read_report(path: Path) -> ET.Element:
    """The root of a JUnit report.

    XML attacks (entity bombs, external entities) are declared in a DOCTYPE,
    which pytest never writes. A file that has one is refused before anything
    in it is expanded.
    """
    parser = ET.XMLParser(target=_NoDoctype())  # noqa: S314 - see above
    parser.feed(path.read_bytes())
    root: ET.Element = parser.close()
    return root


def merge(reports: list[Path]) -> ET.Element:
    joined = ET.Element("testsuites", name="pytest tests")
    seen: set[tuple[str, str]] = set()
    for report in reports:
        root = read_report(report)
        suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
        for suite in suites:
            for case in suite.iter("testcase"):
                key = (case.get("classname", ""), case.get("name", ""))
                if key in seen:
                    raise ValueError(f"{'.'.join(key)} ran in more than one shard")
                seen.add(key)
            joined.append(suite)
    return joined


def main() -> int:
    parser = argparse.ArgumentParser(description="Join JUnit reports of parallel shards.")
    parser.add_argument("--expect", type=int, required=True, help="number of shards")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("reports", type=Path, nargs="*")
    options = parser.parse_args()

    # An unmatched shell pattern arrives as itself.
    reports = [path for path in options.reports if path.is_file()]
    if len(reports) != options.expect:
        print(
            f"::warning title=Missing shards::{len(reports)} of {options.expect} shard reports "
            f"for {options.output}"
        )
    if not reports:
        return 0
    try:
        joined = merge(reports)
    except (ET.ParseError, ValueError) as error:
        print(f"::error title=Shard reports::{error}")
        return 1
    options.output.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(joined).write(options.output, encoding="utf-8", xml_declaration=True)
    print(f"{options.output}: {len(list(joined.iter('testcase')))} tests, {len(reports)} shards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
