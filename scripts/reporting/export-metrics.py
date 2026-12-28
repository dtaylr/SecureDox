#!/usr/bin/env python3
"""Save what Prometheus recorded during a run, for the run dashboard.

    python3 scripts/reporting/export-metrics.py [--url http://localhost:9090]

Runs the queries of the Grafana dashboards below over the whole run, so the
page shows the panels Grafana would, and writes reports/metrics.json for
build-dashboard.ts. Run it before the stack stops; Prometheus loses its data
then. Standard library only. Display only: without Prometheus it warns and
exits 0, and the page says the metrics were not collected.
"""

from __future__ import annotations

import argparse
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# The other two show test and gate results, which the run dashboard has already.
DASHBOARDS = ("service-health", "security-events")
# Grafana's 5 minutes would flatten a run that lasts one or two.
WINDOW = "30s"
MAX_POINTS = 300


def get(url: str, path: str, **params: object) -> dict:
    query = urllib.parse.urlencode(params)
    with urllib.request.urlopen(f"{url}/api/v1/{path}?{query}", timeout=30) as response:  # noqa: S310 - http only, set by the caller
        return json.load(response)["data"]


def series(url: str, expr: str, start: float, end: float, step: int) -> list[dict]:
    result = get(url, "query_range", query=expr, start=start, end=end, step=step)["result"]
    found = []
    for item in result:
        # A quantile over no requests is NaN: a gap, not a zero.
        points = [[t, float(v)] for t, v in item["values"] if math.isfinite(float(v))]
        if points:
            name = " ".join(value for _, value in sorted(item["metric"].items()))
            found.append({"name": name, "points": points})
    return sorted(found, key=lambda one: one["name"])


def export(url: str, now: float) -> dict:
    # Not the oldest sample: a local volume can hold earlier runs.
    started = get(url, "status/runtimeinfo")["startTime"][:19]
    start = datetime.fromisoformat(f"{started}+00:00").timestamp()
    step = max(5, math.ceil((now - start) / MAX_POINTS))
    panels = []
    for name in DASHBOARDS:
        source = ROOT / f"observability/grafana/dashboards/{name}.json"
        for panel in json.loads(source.read_text())["panels"]:
            expr = panel["targets"][0]["expr"].replace("[5m]", f"[{WINDOW}]")
            panels.append(
                {
                    "title": panel["title"],
                    "unit": panel.get("fieldConfig", {}).get("defaults", {}).get("unit", ""),
                    "series": series(url, expr, start, now, step),
                }
            )
    firing = series(url, 'max(ALERTS{alertstate="firing"}) by (alertname)', start, now, step)
    return {
        "start": start,
        "end": now,
        "step": step,
        "window": WINDOW,
        "panels": panels,
        "alerts": [item["name"] for item in firing],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:9090")
    parser.add_argument("--out", default="reports/metrics.json")
    args = parser.parse_args()
    try:
        data = export(args.url, time.time())
    except (urllib.error.URLError, OSError, ValueError, KeyError) as error:
        print(f"::warning::no service metrics from {args.url}: {error}")
        return 0
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data))
    filled = sum(1 for panel in data["panels"] if panel["series"])
    seconds = round(data["end"] - data["start"])
    print(f"{out}: {filled} of {len(data['panels'])} panels have data, over {seconds}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
