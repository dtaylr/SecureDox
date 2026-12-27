#!/bin/sh
# Writes /tmp/config.js from VITE_API_BASE_URL before nginx starts (the nginx
# image runs /docker-entrypoint.d/*.sh in order). The root filesystem is
# read-only, so the file goes to /tmp and default.conf serves it as /config.js.
#
# The value lands inside a script, so it must be a plain URL: anything else
# stops the container instead of becoming script injection.
set -eu

url="${VITE_API_BASE_URL:-}"
case "$url" in
  "") ;;
  *[!A-Za-z0-9:/._-]*)
    echo "40-runtime-config: VITE_API_BASE_URL must be a plain URL (letters, digits, : / . _ -)" >&2
    exit 1
    ;;
esac

printf 'window.__SECUREDOX_CONFIG__ = { apiBaseUrl: "%s" };\n' "$url" > /tmp/config.js
echo "40-runtime-config: API base URL ${url:-<same origin>}"
