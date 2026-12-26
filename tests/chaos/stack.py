"""Control the docker compose stack for fault injection.

Every helper that breaks something puts it back in a `finally` block, so a
failing scenario never leaves the stack degraded for the next one. Restoring
means recreating the service from the compose file with the fault variables
removed from the environment, which returns it to the env-file defaults.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from tests.helpers.api_client import ApiClient
from tests.helpers.retry import wait_until

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT / "infra/docker/docker-compose.yml"

#: Variables the scenarios set on a service. They are stripped from the
#: environment when a service is restored, so it returns to the defaults.
FAULT_VARIABLES = frozenset(
    {
        "OCR_PROVIDER",
        "OCR_VENDOR_URL",
        "OCR_VENDOR_API_KEY",
        "OCR_TIMEOUT_SECONDS",
        "OCR_DEGRADATION_RATE",
        "WORKER_MAX_RETRIES",
        "INTAKE_MAX_BACKLOG",
        "STUCK_CHECK_INTERVAL_SECONDS",
        "STUCK_DOCUMENT_AFTER_SECONDS",
    }
)

API_URL = os.getenv("API_BASE_URL", "http://localhost:8000")
WORKER_METRICS_URL = os.getenv("WORKER_METRICS_URL", "http://localhost:9100/metrics")
QUEUE_NAME = os.getenv("QUEUE_NAME", "securedox:intake")
DEAD_LETTER_QUEUE = f"{QUEUE_NAME}:dead"


def _env_file() -> Path:
    env_file = ROOT / ".env"
    return env_file if env_file.exists() else ROOT / ".env.example"


def compose(
    *args: str,
    overrides: dict[str, str] | None = None,
    timeout: float = 180,
) -> subprocess.CompletedProcess[str]:
    """Run `docker compose` against the project's stack; raise on failure."""
    env = {key: value for key, value in os.environ.items() if key not in FAULT_VARIABLES}
    env.update(overrides or {})
    command = [
        "docker",
        "compose",
        "-f",
        str(COMPOSE_FILE),
        "--env-file",
        str(_env_file()),
        *args,
    ]
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        command,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"{' '.join(command[2:])} exited {result.returncode}:\n{result.stderr[-2000:]}"
        )
    return result


def recreate(service: str, overrides: dict[str, str] | None = None) -> None:
    """Recreate one service (not its dependencies) and wait until it is healthy."""
    compose(
        "up",
        "-d",
        "--no-deps",
        "--no-build",
        "--force-recreate",
        "--wait",
        service,
        overrides=overrides,
    )


@contextmanager
def service_env(service: str, overrides: dict[str, str]) -> Iterator[None]:
    """Run `service` with extra environment, then recreate it with the defaults."""
    unknown = set(overrides) - FAULT_VARIABLES
    if unknown:
        # Anything outside the list would survive the restore and leak into
        # later scenarios.
        raise ValueError(f"not a fault variable: {sorted(unknown)}")
    recreate(service, overrides)
    try:
        yield
    finally:
        recreate(service)


@contextmanager
def service_stopped(service: str) -> Iterator[None]:
    """Stop `service`, then start it again and wait until it is healthy."""
    compose("stop", service)
    try:
        yield
    finally:
        compose("up", "-d", "--no-deps", "--no-build", "--wait", service)


def kill(service: str) -> None:
    """SIGKILL a service: no shutdown handler runs, as in an OOM kill."""
    compose("kill", "-s", "SIGKILL", service)


def start(service: str) -> None:
    compose("up", "-d", "--no-deps", "--no-build", "--wait", service)


def redis_cli(*args: str) -> str:
    """Run one redis-cli command inside the redis container."""
    return compose("exec", "-T", "redis", "redis-cli", "--raw", *args).stdout.strip()


def psql(sql: str) -> str:
    """Run one SQL statement in the postgres container; unaligned, tuples only."""
    return compose(
        "exec", "-T", "postgres", "psql", "-U", "securedox", "-d", "securedox", "-tAc", sql
    ).stdout.strip()


def worker_exec(*args: str) -> str:
    """Run a command inside the worker container (an operator's shell)."""
    return compose("exec", "-T", "worker", *args).stdout


def run_node(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run a repository TypeScript script the way package.json's gate scripts do."""
    node = shutil.which("node")
    if node is None:
        import pytest

        pytest.skip("node is not installed")
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        [node, "--experimental-strip-types", "--no-warnings", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


# --- metrics ----------------------------------------------------------------

# Label values may contain braces (route="/api/v1/documents/{document_id}"),
# so the label block is matched as quoted strings, not "up to the first }".
_SAMPLE = re.compile(
    r'^(?P<name>[a-zA-Z_:][\w:]*)(?:\{(?P<labels>(?:[^"}]|"(?:[^"\\]|\\.)*")*)\})?'
    r"\s+(?P<value>\S+)$"
)
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def scrape(url: str) -> list[tuple[str, dict[str, str], float]]:
    """Return every sample on a Prometheus endpoint as (name, labels, value)."""
    response = httpx.get(url, timeout=5)
    response.raise_for_status()
    return scrape_text(response.text)


def scrape_text(body: str) -> list[tuple[str, dict[str, str], float]]:
    """Parse Prometheus text exposition into (name, labels, value) samples."""
    samples: list[tuple[str, dict[str, str], float]] = []
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        match = _SAMPLE.match(line)
        if match is None:
            continue
        labels = dict(_LABEL.findall(match.group("labels") or ""))
        samples.append((match.group("name"), labels, float(match.group("value"))))
    return samples


def metric(url: str, name: str, **labels: str) -> float:
    """Sum every sample of `name` whose labels include `labels`; 0.0 if absent."""
    return sum(
        value
        for sample_name, sample_labels, value in scrape(url)
        if sample_name == name and all(sample_labels.get(k) == v for k, v in labels.items())
    )


# --- documents --------------------------------------------------------------

#: Statuses the worker leaves a document in once it has finished with it.
PROCESSED = frozenset({"REVIEW_REQUIRED", "VALIDATED", "REJECTED", "FAILED", "QUARANTINED"})


def wait_for_status(
    api: ApiClient,
    document_id: str,
    statuses: frozenset[str] = PROCESSED,
    *,
    timeout_seconds: float = 60,
) -> dict[str, object]:
    """Poll the API until the document reaches one of `statuses`."""
    return wait_until(
        lambda: api.get_document(document_id),
        lambda document: document["status"] in statuses,
        timeout_seconds=timeout_seconds,
        interval_seconds=1,
        description=f"document {document_id} to reach {sorted(statuses)}",
    )


def dead_letter_entry(document_id: str) -> str | None:
    """The raw dead-letter payload for a document, if one is parked."""
    entries = redis_cli("LRANGE", DEAD_LETTER_QUEUE, "0", "-1").splitlines()
    return next((entry for entry in entries if document_id in entry), None)


def replay_dead_letter(payload: str) -> None:
    """What an operator does: move one parked job back onto the intake queue."""
    removed = redis_cli("LREM", DEAD_LETTER_QUEUE, "1", payload)
    if removed != "1":
        raise AssertionError(f"expected to remove 1 dead-letter entry, removed {removed!r}")
    redis_cli("RPUSH", QUEUE_NAME, payload)
