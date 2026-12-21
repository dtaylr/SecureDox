#!/usr/bin/env bash
# Run the k6 upload profile against the running stack.
#
#   scripts/run-performance.sh smoke    short run, used by the merge gate
#   scripts/run-performance.sh load     longer run, used by the release lane
#
# Writes reports/performance-summary.json. Pass/fail is decided by the gate
# against risk-model.yml's release_thresholds, not by k6, so this script only
# fails when k6 itself cannot run or the summary is not written.
set -euo pipefail

PROFILE="${1:-smoke}"
K6_IMAGE="grafana/k6:2.1.0"
API_BASE_URL="${API_BASE_URL:-http://localhost:8000}"
mkdir -p reports
rm -f reports/performance-summary.json

if command -v k6 >/dev/null 2>&1; then
  PROFILE="$PROFILE" API_BASE_URL="$API_BASE_URL" k6 run --quiet tests/performance/k6/upload.js
else
  # No local k6: use the pinned image. Host networking reaches the stack on
  # localhost, which is how the CI runner exposes it.
  docker run --rm --network host --user "$(id -u):$(id -g)" \
    -v "$PWD:/work" -w /work \
    -e PROFILE="$PROFILE" -e API_BASE_URL="$API_BASE_URL" \
    "$K6_IMAGE" run --quiet tests/performance/k6/upload.js
fi

test -s reports/performance-summary.json || {
  echo "k6 finished but reports/performance-summary.json was not written" >&2
  exit 1
}
cat reports/performance-summary.json
