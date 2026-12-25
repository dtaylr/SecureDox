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

FROM nginxinc/nginx-unprivileged:1.27-alpine AS runtime

COPY --chown=root:root infra/docker/web/default.conf /etc/nginx/conf.d/default.conf
COPY --chown=root:root --chmod=0755 infra/docker/web/40-runtime-config.sh /docker-entrypoint.d/40-runtime-config.sh
COPY --from=build --chown=root:root /app/apps/web/dist /usr/share/nginx/html

EXPOSE 3000

USER 101

HEALTHCHECK --interval=10s --timeout=3s --retries=20 \
  CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:3000/healthz"]
