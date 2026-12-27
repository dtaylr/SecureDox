#!/usr/bin/env bash
# Find the upload throughput ceiling on the scale profile (make up-scale first).
#
#   make test-capacity                       default steps
#   RATES="20 40 80" DURATION=30s tests/scale/capacity.sh
#
# Runs tests/scale/k6/capacity.js once per rate, through nginx, waiting for the
# workers to drain the backlog between steps. A step passes when upload p95,
# error rate and dropped iterations stay inside release_thresholds in
# security/policies/risk-model.yml (the same limits the release gate uses).
# Stops after the first failing step.
#
# Writes reports/capacity.json:
#   ceiling_rps          highest passing upload rate (requests/s accepted in SLO)
#   processing_dps       documents/s the workers finished while the backlog grew
#                        (their saturated rate), or null if no step saturated them
#   sustainable_rps      the lower of the two: above it, the backlog grows until
#                        load shedding (INTAKE_MAX_BACKLOG) starts refusing uploads
# plus every step and the machine it ran on. A measurement, not a gate: it
# exits non-zero only when it cannot measure.
#
# Environment: RATES, DURATION (default 60s), WARMUP (default 20s, unrecorded,
# at the first rate: fills connection pools after a fresh start), LB_URL
# (default http://localhost:8080).

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

RATES="${RATES:-5 10 15 20 30 40 60 80}"
DURATION="${DURATION:-60s}"
WARMUP="${WARMUP:-20s}"
LB_URL="${LB_URL:-http://localhost:8080}"
K6_IMAGE="grafana/k6:2.1.0"
ENV_FILE=".env"
[[ -f "$ENV_FILE" ]] || ENV_FILE=".env.example"
COMPOSE=(docker compose -f infra/docker/docker-compose.yml -f infra/docker/docker-compose.scale.yml --env-file "$ENV_FILE")
OUT=reports/capacity
mkdir -p "$OUT"
rm -f "$OUT"/step-*.json reports/capacity.json

threshold() {
  awk -v key="$1:" '$1 == key {print $2}' security/policies/risk-model.yml
}
P95_LIMIT="$(threshold max_p95_upload_latency_ms)"
ERROR_LIMIT="$(threshold max_error_rate_percent)"
DROPPED_LIMIT="1.0"
[[ -n "$P95_LIMIT" && -n "$ERROR_LIMIT" ]] || { echo "capacity: thresholds not found in risk-model.yml" >&2; exit 2; }

redis() { "${COMPOSE[@]}" exec -T redis redis-cli --raw "$@"; }
psql_value() { "${COMPOSE[@]}" exec -T postgres psql -U securedox -d securedox -tAc "$1"; }

backlog() {
  local total
  total="$(redis LLEN securedox:intake)"
  for consumer in $(redis SMEMBERS securedox:intake:consumers); do
    total=$((total + $(redis LLEN "securedox:intake:processing:$consumer")))
  done
  echo "$total"
}

wait_drained() {
  local deadline=$((SECONDS + 600))
  until [[ "$(backlog)" -eq 0 ]]; do
    if ((SECONDS > deadline)); then
      echo "capacity: backlog did not drain within 600 s" >&2
      exit 2
    fi
    sleep 2
  done
}

run_k6() {
  local rate="$1" summary="$2" duration="${3:-$DURATION}"
  if command -v k6 >/dev/null 2>&1; then
    RATE="$rate" DURATION="$duration" LB_URL="$LB_URL" SUMMARY_PATH="$summary" \
      k6 run --quiet tests/scale/k6/capacity.js
  else
    docker run --rm --network host --user "$(id -u):$(id -g)" -v "$PWD:/work" -w /work \
      -e RATE="$rate" -e DURATION="$duration" -e LB_URL="$LB_URL" -e SUMMARY_PATH="$summary" \
      "$K6_IMAGE" run --quiet tests/scale/k6/capacity.js
  fi
}

first_rate="${RATES%% *}"
echo "warm-up: $WARMUP at $first_rate/s (not recorded)"
run_k6 "$first_rate" "$OUT/warmup.json" "$WARMUP" >/dev/null

for rate in $RATES; do
  wait_drained
  started="$(psql_value "select now()")"
  run_k6 "$rate" "$OUT/step-$rate.json"
  finished="$(psql_value "select now()")"
  processed="$(psql_value "select count(*) from documents where processed_at >= '$started' and processed_at < '$finished'")"
  window="$(psql_value "select extract(epoch from timestamptz '$finished' - timestamptz '$started')")"
  backlog_end="$(backlog)"
  verdict="$(python3 - "$OUT/step-$rate.json" "$processed" "$window" "$backlog_end" "$P95_LIMIT" "$ERROR_LIMIT" "$DROPPED_LIMIT" <<'PY'
import json, sys
path, processed, window, backlog, p95, err, dropped = sys.argv[1:]
step = json.load(open(path))
step["processed"] = int(processed)
step["processed_per_s"] = round(int(processed) / float(window), 2)
step["backlog_end"] = int(backlog)
problems = []
if step["p95_ms"] is None or step["p95_ms"] > float(p95):
    problems.append(f"p95 {step['p95_ms']} ms > {p95}")
if step["error_percent"] is None or step["error_percent"] > float(err):
    problems.append(f"errors {step['error_percent']}% > {err}%")
if step["dropped_percent"] > float(dropped):
    problems.append(f"dropped {step['dropped_percent']}% > {dropped}%")
if step["achieved_rps"] < 0.95 * step["target_rps"]:
    problems.append(f"achieved {step['achieved_rps']}/s < 95% of {step['target_rps']}/s")
step["passed"] = not problems
step["problems"] = problems
json.dump(step, open(path, "w"))
print("pass" if step["passed"] else "fail: " + "; ".join(problems))
PY
)"
  echo "step $rate/s: processed $processed in ${window}s, backlog after $backlog_end -> $verdict"
  [[ "$verdict" == pass ]] || break
done

python3 - "$OUT" "$P95_LIMIT" "$ERROR_LIMIT" "$DROPPED_LIMIT" "$DURATION" \
  "$(docker info --format '{{.NCPU}}')" "$(docker info --format '{{.MemTotal}}')" <<'PY'
import glob, json, sys
from datetime import datetime, timezone
out, p95, err, dropped, duration, cpus, mem = sys.argv[1:]
steps = sorted(
    (json.load(open(p)) for p in glob.glob(f"{out}/step-*.json")), key=lambda s: s["target_rps"]
)
passed = [s for s in steps if s.get("passed")]
# The workers are saturated in a step whose backlog kept growing: more arrived
# than they finished, so processed_per_s is their full rate.
saturated = [s for s in steps if s.get("backlog_end", 0) > s["target_rps"] * 5]
ceiling = max((s["target_rps"] for s in passed), default=0)
processing = max((s["processed_per_s"] for s in saturated), default=None)
report = {
    "generated_at": datetime.now(timezone.utc).isoformat(),
    "environment": {"docker_cpus": int(cpus), "docker_memory_bytes": int(mem), "profile": "scale (2 api, 2 worker, nginx)"},
    "thresholds": {"p95_ms": float(p95), "error_percent": float(err), "dropped_percent": float(dropped)},
    "step_duration": duration,
    "ceiling_rps": ceiling,
    "first_failing_step": next((s for s in steps if not s.get("passed")), None),
    "processing_dps": processing,
    "sustainable_rps": min(ceiling, processing) if processing is not None else ceiling,
    "steps": steps,
}
json.dump(report, open("reports/capacity.json", "w"), indent=2)
print(
    f"ceiling {ceiling}/s in SLO; workers {processing if processing is not None else 'not saturated'}"
    f" docs/s; sustainable {report['sustainable_rps']}/s ({cpus} CPUs)"
)
PY
