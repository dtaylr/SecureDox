from __future__ import annotations

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException
from pathlib import Path


def inspect_artifact(path: Path) -> dict:
    """Read bounded CI evidence; missing or invalid files never imply a pass."""
    if not path.is_file() or path.stat().st_size > 5_000_000:
        return {'status': 'unavailable'}
    if path.suffix != '.xml':
        return {'status': 'present'}
    try:
        tree = ET.parse(path)
        root = tree.getroot()
        if root.tag == 'coverage':
            rate = float(root.attrib['line-rate'])
            if not 0 <= rate <= 1: raise ValueError('invalid coverage rate')
            return {'status': 'measured', 'coverage_percent': round(rate * 100, 2)}
        suites = [root] if root.tag == 'testsuite' else list(root.findall('.//testsuite'))
        if not suites: raise ValueError('no suites')
        counts = {key: sum(int(s.attrib.get(key, 0)) for s in suites) for key in ('tests', 'failures', 'errors', 'skipped')}
        if counts['tests'] < counts['failures'] + counts['errors'] + counts['skipped']: raise ValueError('invalid test counts')
        return {'status': 'measured', **counts}
    except (ET.ParseError, DefusedXmlException, ValueError, KeyError):
        return {'status': 'invalid'}
