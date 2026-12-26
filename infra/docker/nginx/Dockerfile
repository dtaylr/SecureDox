# Edge proxy image: the unprivileged nginx base, pinned, plus security fixes
# the upstream image has not picked up yet. The configuration stays mounted
# from infra/docker/nginx (see docker-compose.yml).
#
# The full image, not -slim: the edge loads the njs module (edge_metrics.js).
# Picked on 2026-12-26 by scanning with Trivy (--ignore-unfixed):
# 1.27-alpine had 3 criticals (Alpine 3.21.3 libssl3, libcrypto3,
# brotli-libs); 1.31-alpine has 1 (brotli-libs CVE-2026-111497, installed
# 1.2.0-r1), fixed below. Re-scan before moving either pin, and drop the
# brotli-libs line once the base image ships the fix.
FROM nginxinc/nginx-unprivileged:1.31-alpine@sha256:b5047b9b76845eac124358373c6852377c52e4b05834a47647e955dd91cb8f1e

USER 0
RUN apk add --no-cache brotli-libs=1.2.1-r0
USER 101

EXPOSE 8080

HEALTHCHECK --interval=5s --timeout=3s --retries=20 \
  CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/health"]
