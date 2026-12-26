// Counts the requests nginx answers itself with 429, and serves the counts in
// the Prometheus text format on the internal metrics port (9113).
//
// Those requests never reach the API, so its securedox_rate_limit_triggered_total
// cannot see them. The counts live in a shared memory zone (edge_metrics, see
// default.conf.template), so every nginx worker adds to the same numbers. They
// reset when nginx restarts, which Prometheus handles as a counter reset.

const ZONES = ["api", "auth"];

const MESSAGES = {
  api: "Too many requests. Retry after 1 second.",
  auth: "Too many sign-in attempts. Retry after 60 seconds.",
};

function reject(r, zone) {
  ngx.shared.edge_metrics.incr(zone, 1, 0);
  r.headersOut["Content-Type"] = "application/json";
  r.return(
    429,
    JSON.stringify({
      error: {
        code: "RATE_LIMITED",
        message: MESSAGES[zone],
        correlation_id: r.variables.securedox_correlation_id || "",
        details: [],
      },
    }),
  );
}

function apiRateLimited(r) {
  reject(r, "api");
}

function authRateLimited(r) {
  reject(r, "auth");
}

function metrics(r) {
  const counts = ngx.shared.edge_metrics;
  const lines = [
    "# HELP securedox_edge_rate_limited_total Requests nginx rejected with 429 before they reached the API.",
    "# TYPE securedox_edge_rate_limited_total counter",
  ];
  // njs's classic engine has no for...of.
  for (let i = 0; i < ZONES.length; i++) {
    const zone = ZONES[i];
    lines.push(
      'securedox_edge_rate_limited_total{zone="' +
        zone +
        '"} ' +
        (counts.get(zone) || 0),
    );
  }
  r.headersOut["Content-Type"] = "text/plain; version=0.0.4";
  r.return(200, lines.join("\n") + "\n");
}

export default { apiRateLimited, authRateLimited, metrics };
