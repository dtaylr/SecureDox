// Runtime settings. The production image replaces this file at start-up with
// one written from its environment (infra/docker/web/40-runtime-config.sh), so
// one image serves every environment. Under `vite` dev it stays empty and the
// app falls back to VITE_API_BASE_URL.
window.__SECUREDOX_CONFIG__ = window.__SECUREDOX_CONFIG__ || {};
