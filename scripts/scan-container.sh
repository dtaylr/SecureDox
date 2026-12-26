#!/usr/bin/env bash
set -euo pipefail

mkdir -p reports

if ! command -v docker >/dev/null 2>&1; then
  echo "docker is required for container image scanning." >&2
  exit 127
fi
if ! command -v trivy >/dev/null 2>&1; then
  echo "trivy is required for container image scanning." >&2
  exit 127
fi

# The images that ship: our three services and the edge proxy. Postgres,
# Redis, Prometheus and Grafana here are local stand-ins for managed or
# separately run services, so they are not scanned as part of this product.
docker compose -f infra/docker/docker-compose.yml --env-file .env build api worker web nginx

tmp_report="$(mktemp)"
printf '{"SchemaVersion":2,"Results":[]}' > reports/trivy-images.json

for image in securedox/api:local securedox/worker:local securedox/web:local securedox/edge:local; do
  trivy image \
    --config security/trivy/trivy.yaml \
    --scanners vuln \
    --ignore-unfixed \
    --exit-code 0 \
    --format json \
    --output "$tmp_report" \
    "$image"
  node scripts/security/merge-trivy-reports.mjs reports/trivy-images.json "$tmp_report" "$image"
done

rm -f "$tmp_report"
echo "Container scan report written to reports/trivy-images.json"
