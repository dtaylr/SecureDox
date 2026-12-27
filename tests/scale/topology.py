"""Control the scale-profile stack: replicas, one-container faults, Toxiproxy.

The scale profile (infra/docker/docker-compose.scale.yml) runs 2 API and 2
worker replicas behind nginx, with Toxiproxy in front of Postgres and Redis.
These helpers act on one replica at a time, which the chaos helpers in
tests/chaos/stack.py (whole services) cannot. Every fault is removed in a
`finally` block.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from tests.chaos.stack import scrape_text

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = (
    ROOT / "infra/docker/docker-compose.yml",
    ROOT / "infra/docker/docker-compose.scale.yml",
)
LB_URL = os.getenv("SCALE_LB_URL", "http://localhost:8080")
TOXIPROXY_URL = os.getenv("TOXIPROXY_URL", "http://localhost:8474")
QUEUE_NAME = os.getenv("QUEUE_NAME", "securedox:intake")
BACKEND_NETWORK = os.getenv("SCALE_BACKEND_NETWORK", "docker_backend")


def _env_file() -> Path:
    env_file = ROOT / ".env"
    return env_file if env_file.exists() else ROOT / ".env.example"


def compose(*args: str, timeout: float = 180) -> str:
    """Run `docker compose` with both files; return stdout, raise on failure."""
    command = ["docker", "compose"]
    for path in COMPOSE_FILES:
        command += ["-f", str(path)]
    command += ["--env-file", str(_env_file()), *args]
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        command, cwd=ROOT, capture_output=True, text=True, timeout=timeout, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} exited {result.returncode}:\n{result.stderr[-2000:]}")
    return result.stdout


def docker(*args: str, timeout: float = 60) -> str:
    command = ["docker", *args]
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        command, capture_output=True, text=True, timeout=timeout, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} exited {result.returncode}: {result.stderr}")
    return result.stdout


def containers(service: str) -> list[str]:
    """Running container ids of one service, one per replica."""
    return compose("ps", "-q", "--status", "running", service).split()


def short_id(container: str) -> str:
    """The container's hostname: worker consumer ids start with it."""
    return container[:12]


def redis_cli(*args: str) -> str:
    return compose("exec", "-T", "redis", "redis-cli", "--raw", *args).strip()


def psql(sql: str) -> str:
    return compose(
        "exec", "-T", "postgres", "psql", "-U", "securedox", "-d", "securedox", "-tAc", sql
    ).strip()


def container_metrics(container: str, port: int) -> list[tuple[str, dict[str, str], float]]:
    """Scrape one replica's /metrics from inside it (host ports are not published)."""
    body = docker(
        "exec",
        container,
        "python",
        "-c",
        "import urllib.request, sys; "
        f"sys.stdout.write(urllib.request.urlopen('http://127.0.0.1:{port}/metrics', timeout=5)"
        ".read().decode())",
    )
    return scrape_text(body)


def metric_on(container: str, port: int, name: str, **labels: str) -> float:
    return sum(
        value
        for sample, sample_labels, value in container_metrics(container, port)
        if sample == name and all(sample_labels.get(k) == v for k, v in labels.items())
    )


def edge_rate_limited(zone: str) -> float:
    """securedox_edge_rate_limited_total{zone}: 429s nginx answered itself."""
    container = containers("nginx")[0]
    body = docker("exec", container, "wget", "-qO-", "http://127.0.0.1:9113/metrics")
    return sum(
        value
        for sample, labels, value in scrape_text(body)
        if sample == "securedox_edge_rate_limited_total" and labels.get("zone") == zone
    )


def busy_consumer() -> tuple[str, int] | None:
    """A worker consumer with jobs in its processing list: (hostname, count)."""
    for consumer in redis_cli("SMEMBERS", f"{QUEUE_NAME}:consumers").split():
        taken = int(redis_cli("LLEN", f"{QUEUE_NAME}:processing:{consumer}") or 0)
        if taken:
            return consumer.split("-", 1)[0], taken
    return None


@contextmanager
def partitioned(container: str) -> Iterator[None]:
    """Cut one container off the backend network (DB, Redis), then reconnect it."""
    docker("network", "disconnect", BACKEND_NETWORK, container)
    try:
        yield
    finally:
        docker("network", "connect", BACKEND_NETWORK, container)


# --- Toxiproxy ------------------------------------------------------------------


def toxiproxy_reset() -> None:
    """Remove every toxic and re-enable every proxy."""
    httpx.post(f"{TOXIPROXY_URL}/reset", timeout=5).raise_for_status()


@contextmanager
def toxic(proxy: str, kind: str, stream: str = "downstream", **attributes: int) -> Iterator[None]:
    """Add one toxic to `proxy` (postgres or redis) for the block's duration.

    Kinds used here: latency (latency, jitter in ms), reset_peer (timeout in
    ms), timeout (timeout in ms), bandwidth (rate in KB/s).
    """
    name = f"scale_{kind}_{stream}"
    body = {"name": name, "type": kind, "stream": stream, "toxicity": 1.0, "attributes": attributes}
    response = httpx.post(f"{TOXIPROXY_URL}/proxies/{proxy}/toxics", json=body, timeout=5)
    response.raise_for_status()
    try:
        yield
    finally:
        httpx.delete(f"{TOXIPROXY_URL}/proxies/{proxy}/toxics/{name}", timeout=5)


def toxiproxy_proxies() -> dict[str, dict[str, object]]:
    response = httpx.get(f"{TOXIPROXY_URL}/proxies", timeout=5)
    response.raise_for_status()
    return dict(json.loads(response.text))
