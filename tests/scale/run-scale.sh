#!/usr/bin/env bash
# Run the scale suite against the scale profile (make up-scale first).
#
#   make test-scale                     every scenario
#   tests/scale/run-scale.sh -k idem    extra args go to pytest
#
# Writes reports/junit-scale.xml. The scenarios kill, partition and slow single
# replicas; each restores what it broke. This script then removes every
# Toxiproxy toxic and brings the replica counts back to 2 once more, so an
# interrupted scenario cannot leave the stack degraded.
#
# Environment:
#   PYTHON   interpreter with tests/requirements.txt (default .venv/bin/python)

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-.venv/bin/python}"
ENV_FILE=".env"
[[ -f "$ENV_FILE" ]] || ENV_FILE=".env.example"
COMPOSE=(docker compose -f infra/docker/docker-compose.yml -f infra/docker/docker-compose.scale.yml --env-file "$ENV_FILE")

restore_stack() {
  curl -fsS -X POST http://localhost:8474/reset >/dev/null || return 1
  for network_member in $("${COMPOSE[@]}" ps -q worker api); do
    docker network connect docker_backend "$network_member" 2>/dev/null || true
  done
  "${COMPOSE[@]}" up -d --no-deps --no-build --wait api worker nginx
}

mkdir -p reports
status=0
SECUREDOX_SCALE=1 "$PYTHON" -m pytest tests/scale -v -rxXs \
  --junitxml=reports/junit-scale.xml "$@" || status=$?

if ! restore_stack; then
  echo "run-scale: could not restore the scale profile; check 'docker compose ps'." >&2
  [[ $status -ne 0 ]] || status=1
fi

exit "$status"
