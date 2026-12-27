# Two stages: build the app, then serve the static files from unprivileged
# nginx. The image used to run the Vite dev server, which watches files, burns
# CPU, and is not meant to face clients. For hot reload, run `yarn dev` in
# apps/web, or build the `build` stage and run `npm run dev` in it.

FROM node:24-alpine AS build

WORKDIR /app

COPY apps/web/package.json apps/web/package.json
COPY tsconfig.base.json tsconfig.base.json

WORKDIR /app/apps/web

RUN npm install -g npm@12.0.2 \
    && npm install \
    && npm cache clean --force

COPY apps/web /app/apps/web

RUN npm run build

# Slim variant: static files need no njs, xslt, geoip or perl modules, and
# each one brings its own CVEs. Pinned by digest so a scan result stays true
# until the pin is moved on purpose. Picked on 2026-12-26 by scanning the
# candidates with Trivy (--ignore-unfixed): 1.27-alpine had 3 criticals
# (Alpine 3.21.3 libssl3, libcrypto3, brotli-libs), stable-alpine-slim 4 (in
# nginx itself), this one 0. Re-scan before moving the pin.
FROM nginxinc/nginx-unprivileged:1.31-alpine-slim@sha256:a8cb0f33d51fa107c96fd2bd3a71aaf564ec131e9d2bdf8700944f0ed8b170d7 AS runtime

COPY --chown=root:root infra/docker/web/default.conf /etc/nginx/conf.d/default.conf
COPY --chown=root:root --chmod=0755 infra/docker/web/40-runtime-config.sh /docker-entrypoint.d/40-runtime-config.sh
COPY --from=build --chown=root:root /app/apps/web/dist /usr/share/nginx/html

EXPOSE 3000

USER 101

HEALTHCHECK --interval=10s --timeout=3s --retries=20 \
  CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:3000/healthz"]
