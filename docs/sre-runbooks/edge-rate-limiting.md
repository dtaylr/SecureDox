# Edge Rate Limiting

Alerts: `EdgeRateLimiting`, `SignInRateLimiting`, `EdgeMetricsDown`
(observability/prometheus/alerts.yml).

nginx limits each client IP before a request reaches the API: 10 requests per
second with a burst of 30 on `/api/` (`NGINX_API_RATE`, `NGINX_API_BURST`), and
5 sign-in attempts per minute with a burst of 5 on `/api/v1/auth/login`. A
refused request gets 429 with `Retry-After` (1 s for the API, 60 s for sign-in)
and a JSON error with code `RATE_LIMITED` and a `correlation_id`.

These requests never reach the API, so `rate_limit_triggered_total` does not
see them. nginx counts them itself in `securedox_edge_rate_limited_total{zone}`
(`zone="api"` or `"auth"`), served on port 9113 inside the backend network
(`infra/docker/nginx/edge_metrics.js`). The counts reset when nginx restarts.

## Signals

- `EdgeRateLimiting`: more than 1 API request per second refused for 10
  minutes. Either one client is misbehaving (a retry loop, a script) or real
  traffic has outgrown the per-IP limit, for example many users behind one
  corporate NAT.
- `SignInRateLimiting`: more than 30 refused sign-ins in 5 minutes. Treat as
  possible password guessing until shown otherwise.
- `EdgeMetricsDown`: Prometheus cannot scrape `nginx:9113`. nginx may be down
  (check `/health` through it) or the njs module failed to load (nginx logs a
  `SyntaxError` or `unknown directive "js_import"` and does not start).

## Triage

1. Read the counts: `docker compose -f infra/docker/docker-compose.yml --env-file .env exec nginx wget -qO- http://127.0.0.1:9113/metrics`
2. Find who is being refused: in the nginx access log, count status 429 by client address:

   ```sh
   docker compose -f infra/docker/docker-compose.yml --env-file .env logs nginx --since 15m \
     | awk '$9 == 429 {print $1}' | sort | uniq -c | sort -rn | head
   ```

3. One address dominating means one client. Many addresses means real load:
   compare with `sum(rate(http_requests_total[5m]))` on the API.
4. For sign-in, check the API's `security_access_denied_total` and the audit
   log for the same window, and ask the client for the `correlation_id` from a
   429 body to find its requests.

## Mitigation

- A single misbehaving client: contact its owner; block the address at the
  firewall if it continues. Do not raise the global limit for one client.
- Real traffic over the limit: raise `NGINX_API_RATE` / `NGINX_API_BURST` and
  restart nginx (`up -d nginx`). Check API capacity first (see "Scale profile"
  in docs/qa-strategy/release-gates.md); the limit protects the API.
- Password guessing: leave the sign-in limit in place; it is already slowing
  the attack to 5 attempts a minute per address. Block the addresses and
  review accounts that saw failed sign-ins.
- Metrics down: restart nginx; if it does not start, read its log and check
  `infra/docker/nginx/nginx.conf` still loads `ngx_http_js_module.so`.

## Failure Injection Drill

`make test-edge` (base stack, `tests/scale/test_edge.py`) sends unauthenticated
requests past the API burst and repeated bad sign-ins, then checks each 429
carries `Retry-After`, a `correlation_id`, and that
`securedox_edge_rate_limited_total` rose by exactly the number of 429s
received. The sign-in drill uses up the test host's sign-in allowance for about
a minute.

## Verification

- `securedox_edge_rate_limited_total` stops rising (rate back to 0).
- Requests from the affected client succeed after the `Retry-After` delay.
