"""The run dashboard's service metrics: export from Prometheus, then the page."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXPORT = ROOT / "scripts/reporting/export-metrics.py"
BUILD = ROOT / "scripts/reporting/build-dashboard.ts"


class FakePrometheus(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - name set by http.server
        url = urlparse(self.path)
        if url.path.endswith("/status/runtimeinfo"):
            started = datetime.now(UTC) - timedelta(seconds=60)
            data: dict = {"startTime": started.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")}
        else:
            query = {key: value[0] for key, value in parse_qs(url.query).items()}
            start = float(query["start"])
            assert "[5m]" not in query["query"]
            result = []
            if "ALERTS" in query["query"]:
                result = [
                    {"metric": {"alertname": "CrossTenantAccessAttempt"}, "values": [[start, "1"]]}
                ]
            elif "http_request_duration_seconds_bucket" in query["query"]:
                result = [
                    {
                        "metric": {"route": "/v1/<script>"},
                        "values": [[start, "NaN"], [start + 5, "0.25"], [start + 10, "0.12"]],
                    }
                ]
            elif "securedox_queue_depth" in query["query"]:
                result = [{"metric": {"queue": "intake"}, "values": [[start, "0"]]}]
            data = {"result": result}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"data": data}).encode())

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture
def prometheus():
    server = HTTPServer(("127.0.0.1", 0), FakePrometheus)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def export(url: str, root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, EXPORT, "--url", url, "--out", root / "reports/metrics.json"],
        capture_output=True,
        text=True,
        check=False,
    )


def page(root: Path) -> str:
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["node", "--experimental-strip-types", BUILD, "--root", root, "--out", root / "page"],  # noqa: S607
        check=True,
        capture_output=True,
    )
    return (root / "page/index.html").read_text()


def test_recorded_metrics_are_drawn_on_the_run_page(prometheus: str, tmp_path: Path) -> None:
    result = export(prometheus, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr

    html = page(tmp_path)
    assert html.count("<svg") == 1
    assert "API p95 Latency, peak 250 ms" in html
    assert "Zero throughout: Queue Depth." in html
    assert "CrossTenantAccessAttempt" in html
    assert "/v1/<script>" not in html


def test_missing_metrics_are_reported_not_drawn_as_zero(tmp_path: Path) -> None:
    result = export("http://127.0.0.1:9", tmp_path)
    assert result.returncode == 0
    assert "::warning::no service metrics" in result.stdout

    html = page(tmp_path)
    assert "Not collected in this run." in html
    assert "<svg" not in html
