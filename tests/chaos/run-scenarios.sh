#!/usr/bin/env bash
# Run the fault-injection scenarios in tests/chaos against the running stack.
#
#   make test-chaos                 every scenario
#   tests/chaos/run-scenarios.sh -k queue_outage    extra args go to pytest
#
# Writes reports/junit-chaos.xml, the evidence for the P2 area extended_chaos
# in security/policies/risk-model.yml.
#
# The scenarios stop, kill and recreate services of the compose stack. Each
# one restores what it broke; this script then recreates redis and the worker
# from the env-file defaults once more, so an interrupted scenario cannot leave
# the stack degraded. Run it last, after every other suite.
#
# Environment:
#   PYTHON   interpreter with tests/requirements.txt (default .venv/bin/python)

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-.venv/bin/python}"
ENV_FILE=".env"
[[ -f "$ENV_FILE" ]] || ENV_FILE=".env.example"

restore_stack() {
  # Fault variables must not leak into the restore.
  env -u OCR_PROVIDER -u OCR_VENDOR_URL -u OCR_VENDOR_API_KEY -u OCR_TIMEOUT_SECONDS \
    -u OCR_DEGRADATION_RATE -u WORKER_MAX_RETRIES -u INTAKE_MAX_BACKLOG \
    -u STUCK_CHECK_INTERVAL_SECONDS -u STUCK_DOCUMENT_AFTER_SECONDS \
    docker compose -f infra/docker/docker-compose.yml --env-file "$ENV_FILE" \
    up -d --no-deps --no-build --wait redis api worker
}

mkdir -p reports
status=0
SECUREDOX_CHAOS=1 "$PYTHON" -m pytest tests/chaos -v -rxX \
  --junitxml=reports/junit-chaos.xml "$@" || status=$?

if ! restore_stack; then
  echo "run-scenarios: could not restore redis, api and worker; check 'make ps'." >&2
  [[ $status -ne 0 ]] || status=1
fi

exit "$status"
