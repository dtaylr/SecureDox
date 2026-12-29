# Release Gates

The release gate converts quality, security, reliability, data integrity, and
AI-generated-test-review evidence into one decision.

Run locally:

```bash
yarn gate:release                     # release lane: GO or NO-GO
yarn gate:release --lane pr --no-fail # pr lane: GO, ADVISORY or NO-GO
```

The script writes `reports/release-readiness.json`,
`reports/release-readiness.md` and `reports/release-readiness.prom`, and exits
non-zero on `NO-GO` unless `--no-fail` is given. In GitHub Actions it also
appends the Markdown to the job summary and prints an annotation with the
decision.

### Lanes

Both lanes apply the same failure rules. They differ only in what missing
evidence means.

| Lane                | Where                                                       | Missing evidence                                                   | Decisions                 |
| ------------------- | ----------------------------------------------------------- | ------------------------------------------------------------------ | ------------------------- |
| `release` (default) | `release-gates.yml` on push to `main` and manual dispatch   | a blocker (or a warning, for the warning-only items)               | `GO`, `NO-GO`             |
| `pr`                | `release-gates.yml` advisory job, and `merge-gate.yml` gate | listed under "Not collected in this lane" with the check that does | `GO`, `ADVISORY`, `NO-GO` |

In the `pr` lane, a real failure (a failing suite, a secret finding, a
critical vulnerability, a threshold breach) is still `NO-GO`. With no
failures and some evidence not collected, the decision is `ADVISORY`, never
`GO`, because the evidence is partial. For example, a pull request has no
container image scan; the scorecard lists it as checked by the
`container image scan` job in `security-gates.yml`.

In the merge gate, the `pr` lane also reads the merge gate plan
(`reports/merge-gate-plan.json`, or `--plan <path>`). The plan lists the
reports the areas touched by the change need. A missing report then means
one of three things:

| Missing report                                    | Status                  | Effect                                                                 |
| ------------------------------------------------- | ----------------------- | ---------------------------------------------------------------------- |
| the plan lists it                                 | 🔴 missing (🟠 if warn) | a blocker: "\<item\>: evidence is missing, and this change needs it"   |
| the plan does not list it                         | ⚪ not needed           | listed under "Not needed for this change"; main's release lane runs it |
| produced by another workflow (scans, SBOM, flake) | 🟡 not collected here   | listed under "Not collected in this lane" with the check that runs it  |

Without a plan (the `release-gates.yml` advisory job), every missing report
is "not collected here".

## Gate Categories

### Quality Gates

Blockers:

- Any critical path API or e2e test fails.
- Critical path test evidence is missing: the API, e2e or OCR suite has no
  report, or every test in it skipped. A skipped test proves nothing, so it
  counts as missing, not passed.
- Contract tests are missing or failing.
- Critical path pass rate is below `GATE_MIN_CRITICAL_PATH_PASS_RATE`. The
  rate counts executed tests only; skips are left out.
- Flake rate exceeds `GATE_MAX_FLAKE_RATE`. The release lane runs the e2e
  suite with one retry (`PLAYWRIGHT_RETRIES=1`), then `yarn check:flake`
  counts the tests that failed and passed on the retry. The merge gate runs
  without retries, so a flaky failure still fails there. A summary from a run
  without retries counts as missing flake evidence, not as 0%.

### Security Gates

Blockers:

- Any secret is found.
- Any SAST blocker is found.
- Any IDOR/security access test fails or is missing.
- Upload validation security test fails or is missing.
- Sensitive log leakage is detected or redaction evidence is missing.
- Any critical dependency vulnerability is found.
- Any critical container vulnerability is found.
- SBOM artifacts are missing.

### Reliability Gates

Blockers:

- p95 upload latency exceeds `GATE_MAX_P95_MS`.
- Error rate exceeds `GATE_MAX_ERROR_RATE`.

Missing performance evidence is a warning in early phases and can be promoted
to a blocker as the performance suite matures.

### Data Integrity Gates

Blockers:

- DB smoke test fails.
- Audit log validation fails or is missing.
- Audit sequence does not include upload and submission evidence.

### AI-Generated-Test Review Gates

Blockers:

- Any generated test listed in `tests/reports/generated-test-review.json` lacks
  human approval.

## Output

The JSON includes:

- `release_decision`
- `lane`
- `quality`
- `security`
- `reliability`
- `data_integrity`
- `ai_generated_tests`
- `blockers`
- `warnings`
- `not_collected` (pr lane only: item, the check that collects it, and
  `reason`: `elsewhere` or `not_needed`)
- `metrics` (one row per metric: value, requirement, source, `status` and
  `level`)
- `evidence`
- `generated_at` (ISO 8601, UTC)

A scan count (secrets, SAST, critical vulnerabilities) is `null` when its
report is absent, never `0`. A scan report that exists but does not parse
is a blocker in both lanes, so a broken report never reads as clean.

The Markdown report leads with the decision, then blockers, warnings, the
items not collected and not needed (pr lane), and a metrics table with each
value, its requirement and the evidence file it came from.

### Reading the report

GitHub Markdown cannot color text, so each status starts with a colored
marker:

| Marker                | Meaning                                                 |
| --------------------- | ------------------------------------------------------- |
| 🟢 passed             | the evidence is here and meets the requirement          |
| 🔴 failed / missing   | failed, or required for this change and absent (blocks) |
| 🟠 missing            | absent, warning-level only (does not block)             |
| 🟡 not collected here | another check produces it; see the Note column          |
| ⚪ not needed / info  | not needed for this change, or informational            |

The decision heading uses 🟢 `GO`, 🟡 `ADVISORY` and 🔴 `NO-GO`. The merge
gate table uses the same markers, and an area the change does not touch
reads "⚪ not needed", not "pass".

"Unit line coverage" is informational: it shows the line rate from
`reports/coverage-unit.xml`. The threshold is enforced earlier, by the merge
gate unit job: 82% of lines and branches together (`fail_under` in
`pyproject.toml`).

### Timestamps

Reports are rendered once on the runner, so they cannot follow each
reader's timezone. They use `REPORT_TIMEZONE` (an IANA name), with a
12-hour clock and the UTC time alongside, for example
`Dec 23, 2026, 10:32:46 AM EST (Dec 23, 2026, 3:32:46 PM UTC)`. Both
`merge-gate.yml` and `release-gates.yml` set it from the repository
variable `REPORT_TIMEZONE`, defaulting to `America/New_York`. To change it:
Settings > Secrets and variables > Actions > Variables. An invalid name
falls back to UTC and says so. The JSON keeps ISO UTC.

### Where to find the reports

| What                                   | Where in GitHub                                                                                 |
| -------------------------------------- | ----------------------------------------------------------------------------------------------- |
| Merge gate table and pr-lane scorecard | the sticky comment on the PR; or Actions > the `merge-gate` run > Summary                       |
| Release scorecard (release lane)       | Actions > `release-gates` run on `main` > Summary; artifact `release-readiness`                 |
| Flake rate                             | artifact `release-readiness` from a `main` run (`reports/flake-summary.json`)                   |
| Unit coverage                          | the "Unit line coverage" row; artifact `merge-gate-unit` (`coverage-unit.xml`)                  |
| Playwright HTML report, JUnit files    | artifact `merge-gate-evidence`                                                                  |
| Merge gate JSON and plan               | artifact `merge-gate-report`                                                                    |
| Secret, SAST, dependency scans, SBOM   | Actions > `security-gates` run; artifacts `security-evidence` and `container-security-evidence` |
| Check results per PR                   | the PR's Checks tab                                                                             |

Artifacts are listed at the bottom of a run's Summary page.

### Run dashboard

The merge gate, the release lane and the nightly scale run each end with a
dashboard job (`.github/actions/run-dashboard`). It decides nothing. On the
run's Summary page it adds the headline numbers, a chart of test time per
suite, and a link that opens the full page in the browser: service metrics,
slowest tests, results per suite, risk areas, and links to the Playwright
reports. Playwright's
own charts are on its Speedboard tab (the stopwatch icon).

- Links need a GitHub sign-in and expire after 30 days. They follow the
  repository's visibility: anyone signed in can open them on a public
  repository, only people with access on a private one.
- Service metrics are what Prometheus recorded while the tests ran: request
  rate, latency, queue depth, access denials, audit events and alerts. A gap in
  a line is a service that was down, which the chaos scenarios cause. The data
  is `reports/metrics.json`, in the run's zipped evidence artifact.
- When an end-to-end test fails or is flaky, "Failure screenshots and videos" is
  linked too, on the dashboard and on the run's Summary page. It is one page with
  the screenshots, videos and traces inside it, written by
  `tests/e2e/reporters/failure-media.ts`. Above 60 MB it leaves out traces first,
  then videos, and says so. The zipped `merge-gate-evidence` artifact has them all.
- Locally: `node --experimental-strip-types scripts/reporting/build-dashboard.ts`
  writes `reports/dashboard/index.html` from the reports you already have. With
  the stack up, run `python3 scripts/reporting/export-metrics.py` first to
  include its metrics.

The scorecard reads its thresholds from `release_thresholds` in
`security/policies/risk-model.yml`. A `GATE_*` environment variable still
overrides the file for one run.

## Merge Gate (Tier Policy)

The merge gate blocks a pull request into `main` when it would break a P0
area. It is driven by one file, `security/policies/risk-model.yml`:

- `risk_tiers` puts every area in P0, P1 or P2.
- `tier_policy` says what a failure or missing evidence means in each tier.
- `areas` lists, per area, the paths that trigger it and the evidence that
  proves it.
- `merge_gate` lists the runtime and gate paths and the waiver limit.

### Cases and conditions

| Case                                             | P0          | P1                 | P2     |
| ------------------------------------------------ | ----------- | ------------------ | ------ |
| Evidence passes                                  | pass        | pass               | pass   |
| A required test fails                            | block       | block              | warn   |
| Evidence missing, or every matching test skipped | block       | warn               | ignore |
| Valid waiver in `waivers.yml`                    | not allowed | block becomes warn | n/a    |

When an area applies to a PR:

- A P1 or P2 area applies when the PR changes one of its own paths.
- Every P0 area applies when the PR changes any runtime path (`apps/api`,
  `apps/worker`, `apps/web`, shared packages, `infra/docker`). P0 behaviour
  lives in shared code, so a change anywhere in the runtime can break it.
- Every P0 area also applies when the PR changes the gate itself (policy,
  gate scripts, gate workflows, ruleset, `package.json`).
- If the diff cannot be computed, every area applies (fail closed).
- A PR that touches no area (for example docs only) passes without starting
  the stack.

### Test selection

The plan job lists the reports the applicable areas read (`reports` in
`reports/merge-gate-plan.json` and the job output). The evidence job runs a
suite only when its report is on that list, and logs each skipped suite with
the report nobody needed:

| Change                    | Suites that run                                  |
| ------------------------- | ------------------------------------------------ |
| docs only                 | none (the stack does not start)                  |
| `tests/performance/k6/**` | the k6 smoke                                     |
| `tests/chaos/**`          | the two critical chaos scenarios                 |
| `tests/contract/**`       | the contract replay                              |
| any runtime path          | every suite a P0 area reads, plus matching P1/P2 |

- Unit tests always run in their own job; the unit report alone never
  starts the stack.
- Selection only decides what runs, never what is judged. A selected suite
  that fails or never writes its report is missing evidence, which blocks
  for P0.
- Runtime changes save little: every P0 area applies to them, and P0 areas
  read most reports. The gain is for test, harness and performance changes.
- `yarn test:gates` checks that every report the policy names has a suite in
  `merge-gate.yml` that writes it, and that no suite is selected for a report
  no area reads.
- The release lane runs every suite.

Other rules:

- A test selector that matches no test, or only skipped tests, counts as
  missing evidence. A suite that skipped because the API was down can never
  pass a P0 area.
- Failing tests that no area claims are listed as warnings, so a failure is
  never hidden because nobody mapped it.
- An unreadable policy or waivers file fails the gate.
- The policy loader refuses a `tier_policy.P0` that is not
  `block / block / not waivable`. Weakening P0 means changing the code and
  its tests, not one line of YAML.

### Waivers

`security/policies/waivers.yml` holds release exceptions. A waiver needs an
area in a waivable tier, a reason, an https issue link, an owner, and an
`expires` date no more than `merge_gate.max_waiver_days` (30) ahead. An
invalid or expired waiver is ignored and the gate says why.

### Where it runs

| Workflow             | Event              | What it does                                                                                  |
| -------------------- | ------------------ | --------------------------------------------------------------------------------------------- |
| `merge-gate.yml`     | pull request       | plan, unit tests, start the stack if needed, evaluate; job `merge gate` is the required check |
| `merge-gate.yml`     | pull request       | advisory: pr-lane scorecard over the same evidence, one PR comment updated in place           |
| `quality-checks.yml` | pull request, push | ruff, ruff format, mypy strict, ESLint, tsc; job `lint and typecheck` is required             |
| `release-gates.yml`  | pull request       | advisory: stackless suites and the pr-lane scorecard in the job summary                       |
| `release-gates.yml`  | push to `main`     | `Release tier policy` step evaluates every area after the scorecard                           |
| `security-gates.yml` | pull request, push | secrets, critical vulnerabilities and SBOM; P0 areas delegate to these checks                 |

Run it locally against reports you already have:

```bash
yarn test:gates
yarn gate:tiers plan --base origin/main --head HEAD
yarn gate:tiers evaluate --base origin/main --head HEAD --no-fail
yarn gate:tiers evaluate --all --no-fail     # release view, every area
```

### Chaos scenarios

`make test-chaos` (`tests/chaos/run-scenarios.sh`) runs the fault-injection
scenarios in `tests/observability/failure-injection-scenarios.json` against
the running stack and writes `reports/junit-chaos.xml`, the evidence for the
P2 area `extended_chaos`. Each scenario links to the runbook it exercises.

| Scenario                     | Fault                                                                   |
| ---------------------------- | ----------------------------------------------------------------------- |
| `ocr-degradation-latency`    | worker with `OCR_DEGRADATION_RATE=1.0`                                  |
| `ocr-vendor-unavailable`     | worker pointed at an OCR vendor that refuses connections                |
| `release-evidence-missing`   | tier gate and scorecard run with no evidence at all                     |
| `cross-tenant-access-denied` | one tenant reads another tenant's document; token-less reads            |
| `secret-detected`            | a generated token through gitleaks and the scorecard                    |
| `queue-outage-during-upload` | Redis stopped during an upload                                          |
| `worker-crash-recovery`      | worker SIGKILLed with jobs queued, in flight, or in backoff             |
| `intake-load-shedding`       | API with `INTAKE_MAX_BACKLOG=5`, worker stopped, uploads past the limit |
| `stuck-document-recovery`    | a queued document's job removed from Redis, its row aged                |

The scenarios stop, kill and recreate services, so they only run with
`SECUREDOX_CHAOS=1` (the script sets it), and each one restores what it broke.
All of them run in the release lane, on every push to `main`: three shards, each
with its own stack, beside the other release evidence. A PR that
touches `extended_chaos` runs two of them, in a job of their own beside the
evidence job, to keep the merge gate under 10 minutes: a worker killed with a
job in flight, and Redis stopped during an upload. Those are the two faults
that could lose a document.

A scenario that exposes an unfixed bug is recorded under `known_gaps` in the
catalogue as a strict xfail: it is not evidence, and it fails once the bug is
fixed, so the marker gets removed and the test is added to the evidence. The
two worker job-loss scenarios went through that cycle (fixed in 326dc1d).

The scenarios also pin two observability fixes: a cross-tenant read is
counted as `security_access_denied_total{reason="cross_tenant"}` and alerts
through `CrossTenantAccessAttempt`, and `securedox_job_retries_total` counts
each scheduled retry once.

Added on 2026-12-23, after Phase 0 measured each gap:

- **Load shedding.** With the worker stopped, 601 of 601 uploads used to be
  accepted and the Redis list grew without bound. Once the intake backlog
  reaches `INTAKE_MAX_BACKLOG` (default 5000), uploads now get 503,
  `SERVICE_BUSY`, `Retry-After: 30`, nothing is stored, and
  `securedox_intake_shed_total` counts them (alert `IntakeLoadShedding`).
- **Stuck documents.** The worker sets `securedox_documents_stuck{status}`
  every minute (alert `DocumentsStuck`); `python -m worker.recovery` lists
  them and `--apply` re-stages the ones with no live job.
- **Retries.** Backoff waits carry +/-50% jitter, so jobs that failed
  together do not retry together. `WORKER_MAX_RETRIES` counts attempts; its
  default rose from 3 (dead-letter about 5 s after the first failure) to 5
  (about 80 s), so a minute-long OCR vendor outage is ridden out.
- **Queue depth.** The worker sets `securedox_queue_depth` every second for
  `intake`, `delayed`, `processing` and `dead`; before, only `/ready` set it,
  and only for the main list.
- **Duplicate uploads racing.** Identical uploads sent together got 9 x 500
  and left the losers' bytes in storage; they now get one 202 and 409s.
- **Edge.** nginx crash-looped as configured and its rate limit answered
  503 with no `Retry-After`. It now runs unprivileged with a healthcheck and
  answers 429 with `Retry-After` (1 s for the API, 60 s for sign-in).
- **Edge 429s are counted.** nginx answers rate-limited requests itself, so
  the API never saw them. nginx now counts them in
  `securedox_edge_rate_limited_total{zone="api"|"auth"}` (njs, shared memory,
  port 9113 on the internal network only). Prometheus scrapes it, and three
  alerts watch it: `EdgeRateLimiting`, `SignInRateLimiting` and
  `EdgeMetricsDown` (runbook `docs/sre-runbooks/edge-rate-limiting.md`).
- **The web image serves a build.** It used to run the Vite dev server: a
  file watcher that used about a quarter of a CPU and is not meant to face
  clients. It now builds the app and serves it from unprivileged nginx with a
  read-only filesystem (7 MB of memory when idle). The API URL is read at
  start, so one image serves every environment, and a value that is not a
  plain URL stops the container.
- **Database outages are 503, not 500.** A statement timeout, a dropped
  connection or an exhausted pool now returns 503 `DATABASE_UNAVAILABLE` with
  `Retry-After: 5`. The capacity search found this: a starved Postgres made
  uploads fail with 500s, which tell a client nothing.
- **API sessions have an idle-in-transaction limit too.** It is 60 s, against
  15 s for the worker, because intake writes to storage inside its
  transaction. Without a limit, a cut-off request keeps a table lock, and a
  migration's `ALTER TABLE` then queues behind it, with every other query
  queued behind that.
- **Redis commands are bounded in time.** Neither the API's nor the worker's
  Redis client had a socket timeout or keepalive. On a half-open connection
  (a partition, a failover) a command hung until the kernel gave up on TCP
  retransmits, which takes minutes. A worker back from a partition could then
  stay silent and miss rejoining the consumer registry. Every client now
  comes from `app.services.queue.connect_redis`: 5 s per command for the API,
  10 s for the worker (longer than its 5 s blocking read), keepalive, and a
  health check on connections idle for 30 s.
- **Dead-letter triage.** `python -m worker.recovery --dead-letter [--apply]`
  drops entries whose document has since finished, replays live ones with a
  fresh retry budget, and leaves unreadable ones for a human. It replaces a
  manual `LMOVE` that replayed blindly.
- **A worker cut off mid-job.** The scale profile's partition scenario found
  three faults, each now fixed and pinned by a unit test:
  - The cut-off worker's open transaction kept row locks. The survivor's
    updates hit the 5 s `statement_timeout` 15 times, used up 5 attempts and
    dead-lettered 3 of 150 documents. The worker now sets
    `DB_IDLE_IN_TRANSACTION_TIMEOUT_MS` (default 15000), so Postgres ends a
    silent session and frees its locks. The worker also does no I/O inside a
    transaction, so the timeout cannot fire on a healthy worker.
  - When the network came back, the cut-off worker wrote its stale status
    over a document the survivor had finished (1 of 150 finished twice).
    Every status change now locks the row and re-reads the status in the
    transaction that makes the change; a finished document is left alone
    and the worker logs `job_superseded`.
  - The survivor drops a reaped worker from the consumer registry, and the
    returning worker never rejoined. A later crash of that worker would have
    stranded its jobs. Each heartbeat now re-adds the worker.
  - Found on 2026-12-25 (1 partition run in 7): a session the cut-off worker
    left halfway through the extended protocol (query sent, no Sync) is
    "active" to Postgres, waiting for the client, so neither the
    idle-in-transaction timeout nor `statement_timeout` ends it. Behind a
    proxy that stays connected (Toxiproxy here, PgBouncer or a cloud proxy in
    production) its row lock outlived the idle sessions by about 85 s; the
    survivor used up 5 attempts and dead-lettered 1 document of 150, which
    finished late after the heal. Reproduced on demand: such a session held
    its lock past 30 s while an idle one was ended at 15 s. Each worker now
    sets its Postgres `application_name` to `securedox-worker:<consumer id>`,
    and reaping a dead consumer first ends its sessions with
    `pg_terminate_backend` (same role, no extra privilege), then requeues its
    jobs. Pinned by unit tests and by
    `test_a_dead_consumers_stuck_session_is_ended_when_it_is_reaped`, which
    builds that session against the real stack (lock freed in about 3 s;
    20 s timeout when the reaper cannot match it).
- **Image CVEs, found by the release security policy on 2026-12-26.** The
  web image's base (`nginx-unprivileged:1.27-alpine`, Alpine 3.21.3) had 3
  critical CVEs (libssl3, libcrypto3, brotli-libs). It now uses
  `1.31-alpine-slim` (Alpine 3.24.2, 0 criticals; the slim variant drops the
  njs, xslt and geoip modules a static file server never needs). The edge
  proxy ran the same old image and was never scanned. It now builds
  `securedox/edge:local` from `infra/docker/nginx/Dockerfile` (full
  `1.31-alpine` for njs, plus `brotli-libs=1.2.1-r0` until the base image
  ships the fix: 0 criticals), and `scripts/scan-container.sh` scans it.
  Both bases are pinned by digest, so a scan result holds until a pin is
  moved on purpose. Not scanned, because they stand in for managed or
  separately run services: Postgres (1 critical), Prometheus (5), Grafana
  (10), Toxiproxy (2); upgrade them where you run them.
- **nginx looks up the API and web containers at run time.** It read the
  names once at start, so it exited while the API was down ("host not found
  in upstream", 12 restarts) and kept sending traffic to a replaced
  container's old address: with the API on a new IP, every request through
  nginx was 502 until nginx restarted. The upstreams now use `resolve` with
  the container's own DNS servers (`NGINX_LOCAL_RESOLVERS`, answers cached
  10 s), keep their keepalive pools, and fail over fast (connect timeout 2 s,
  3 tries, a failed API replica out for 10 s). Measured after the fix: the
  API on a new IP gives 401 (the API answering) on every request, and nginx
  starts with the API stopped, serves the web app, and recovers when the API
  returns, with no restarts. See Known limits for an abrupt replica crash.

### Scale profile

`make up-scale` runs the stack as a small production topology:
two API replicas behind nginx, two worker replicas, and Toxiproxy between the
services and Postgres and Redis (`infra/docker/docker-compose.scale.yml`).
`make seed-volume` adds 200,000 finished documents across 50 tenants, skewed
so the largest tenant holds about a quarter (54,246) and the smallest 1,354.
`make test-scale` (`tests/scale/run-scale.sh`) then runs `tests/scale/`, and
`make test-edge` runs the nginx checks against the base stack.

The merge gate runs only the edge checks. The P2 area
`scale_resilience` covers the queue, the worker, auth tokens across replicas,
the database session and schema, the compose files and nginx (decision 6 of
the plan). When a change touches one of those, the planner sets
`needs_scale=true` and selects `reports/junit-scale.xml` and
`reports/junit-edge.xml`. The evidence job runs the edge checks with the other
suites. The scale suite itself does not run on pull requests, so there the
area reads "missing", which P2 ignores. A scale problem therefore shows up in
the next nightly run, not on the PR. To check a risky change before merging,
start `scale-nightly` by hand on its branch (Actions > scale-nightly > Run
workflow).

The full suite runs nightly in `.github/workflows/scale-nightly.yml`
(06:17 UTC, or by hand), with the 200,000-row seed and the capacity search.
That workflow is not a required check: a red run starts an investigation, it
does not block a merge.

| File                     | What it checks                                                                                                |
| ------------------------ | ------------------------------------------------------------------------------------------------------------- |
| `test_edge.py`           | nginx answers 429 with `Retry-After` and counts each one; edge metrics stay internal                          |
| `test_topology.py`       | requests reach both API replicas; losing one replica fails no reads                                           |
| `test_two_consumers.py`  | 200 documents, the busy worker killed mid-job: each document finishes exactly once                            |
| `test_idempotency.py`    | 10 identical uploads raced across replicas: one row, one stored object                                        |
| `test_network_faults.py` | 200 ms database latency, Redis connections reset, one worker partitioned, a dead worker's stuck session ended |
| `test_volume.py`         | the list, filter, duplicate and stuck-document queries use their index on 200k rows                           |

Measured on a 2-CPU, 2 GB local Docker VM on 2026-12-23:

- Upload p95 rose from 288 ms to 3,694 ms with 200 ms added to every
  Postgres response. No upload failed.
- Re-measured on 2026-12-25: an upload on a warm connection makes about 17
  round trips (3.4 s at 200 ms). One that opens a new connection takes about
  10.5 s, because asyncpg introspects the enum types and parses every
  statement again on each new connection (seen in the Postgres statement
  log). How many connections the pool replaces during the 20 uploads varies,
  so the test bounds the median (5,000 ms) and the slowest upload
  (15,000 ms) instead of p95. The API pool hands out the most recently used
  connection first (`pool_use_lifo`), so light traffic stays on warm
  connections. Known limit: after a database failover to a distant region,
  every new connection pays that setup cost.
- With Redis connections reset, uploads still got 202 and waited in the
  outbox until Redis came back.
- Query times on the seeded table: tenant document list 1.25 ms (largest
  tenant) and 1.33 ms (smallest), duplicate lookup 1.65 ms, status filter
  3.20 ms, stuck-document scan 0.31 ms. Before the
  `ix_documents_tenant_created_id` index, the smallest tenant's first page
  read 21,628 rows to discard them and took 19 to 20 ms, growing with the
  table.

#### Capacity

`make test-capacity` (`tests/scale/capacity.sh`, k6 script
`tests/scale/k6/capacity.js`) uploads through nginx at a constant arrival
rate, one 60 s step per rate (5, 10, 15, 20, 30, 40, 60, 80 per second after
a 20 s warm-up), and waits for the workers to drain between steps. A step
passes when upload p95, error rate and dropped iterations stay inside
`release_thresholds` (800 ms, 1%, and 1%). It stops at the first failing step
and writes `reports/capacity.json`:

- `ceiling_rps`: the highest passing rate.
- `processing_dps`: documents per second the workers finished in a step
  where the backlog kept growing, so their full rate (null if no step
  saturated them).
- `sustainable_rps`: the lower of the two. Above it the backlog grows until
  load shedding (`INTAKE_MAX_BACKLOG`) starts refusing uploads with 503.

The nightly run writes the figures and the runner's CPU count to its step
summary. Treat them as a trend on fixed hardware; production capacity needs
the same script against staging.

### Making it required

Branch protection is defined in `.github/rulesets/main.json`. It requires a
pull request into `main`, blocks force pushes and branch deletion, and
requires these checks to pass on an up-to-date branch:

- `merge gate`
- `lint and typecheck`
- `static security gates`
- `container image scan`
- `release security policy`
- `platform and iac checks`

`yarn test:gates` checks that every required check is a real job name, so a
renamed job cannot leave PRs waiting on a check that never reports.

To go live:

1. Merge the PR that adds the gate. Its own `merge gate` check is not yet
   required, so it can merge even while red.
2. Confirm the `merge gate` job is green on a fresh PR. While the P0 suites
   fail on `main`, every runtime PR will be blocked.
3. Sign in with `gh auth login` (admin on the repository).
4. Dry run: `scripts/gates/apply-main-ruleset.sh`
5. Apply: `scripts/gates/apply-main-ruleset.sh --apply`

To roll back, set the ruleset to Disabled under Settings > Rules > Rulesets.

### Repository security settings

Four settings live in the repository, not in CI: Dependabot alerts,
Dependabot security updates, secret scanning, and secret scanning push
protection. CI already scans for secrets and vulnerable dependencies on every
PR; these settings also cover pushes to any branch and advisories published
after a merge.

1. Dry run: `scripts/security/apply-repo-security-settings.sh` shows the
   current state of all four.
2. Apply: `scripts/security/apply-repo-security-settings.sh --apply` turns on
   whatever is off, reads the settings back, and exits non-zero if any is
   still off.

The script only turns settings on, so re-running it is safe. Dependabot fix
PRs must pass the same required checks as any other PR. No workflow reads
repository secrets, so those PRs can pass. To turn a setting off, use
Settings > Code security.

### Known limits

- The policy and the workflow are read from the PR's own branch. A PR can
  edit them, and that edit is visible in review, but with no required
  approver nothing stops it. Add CODEOWNERS for `.github/`,
  `security/policies/` and `scripts/gates/` with a required review once there
  is a second maintainer.
- `visual_regression` and `exploratory_edge_cases` (both P2) have no
  automated evidence yet. They report "missing", which P2 ignores.
- On a PR that touches `extended_chaos` (P2), only the two critical scenarios
  run, so the area reads "missing" there. The release lane runs them all. See "Chaos scenarios" below.
- `performance_regression` runs the k6 smoke profile (3 users, 20 s) on
  shared CI runners, so its p95 is noisier than a dedicated environment.
  The release lane runs the longer load profile (on `main` at 326dc1d:
  12,418 requests, p95 125.64 ms, 0% errors, against an 800 ms limit). A
  2-CPU local Docker VM can exceed the limit; judge by the CI artifact.
  An upload refused with 503 counts as an error. If "Uploads Shed" rises in the
  run's metrics, the worker fell behind: compare its speed with the previous
  release before changing the load (2026-12-29: it had become slower).
- The flake rate covers the e2e suite only, which is 3 tests today (one
  spec in three browsers). One flaky test is 33%, over the 2% limit, so the
  rate is a coarse tripwire, not a statistic. It gets meaningful as the
  suite grows.
- `scripts/check-coverage-regression.ts` is not run by any workflow; the
  unit coverage minimum is `fail_under` in `pyproject.toml`.
- Scan results are not uploaded as SARIF, so the repository Security >
  Code scanning tab stays empty; read the `security-evidence` artifact.
- The capacity ceiling is measured nightly on a 4-vCPU CI runner
  (`make test-capacity`, "Capacity" below), not on production hardware. A
  2-CPU local Docker VM cannot give a stable number: identical 30 to 60 s
  runs at 4 uploads/s gave a p95 anywhere from 99 to 852 ms. Give Docker
  Desktop more CPUs, or run it in staging, before quoting a local figure.
- `scale_resilience` is P2: a failing scale run warns and never blocks.
  Promote it to P1 once the nightly run has a green record in CI.
- When an API replica dies abruptly, nginx can retry the dead address once
  more, so the first request after the crash can get a 504: 1 kill in 12 on
  2026-12-26, so `test_losing_an_api_replica_does_not_fail_reads` (P2) can
  fail now and then. A per-request lookup (`proxy_pass` with a variable)
  passed 6 of 6 but dropped the keepalive pool: k6 smoke p95 went from about
  200 to 280 ms to 204 to 969 ms (median about 390) on the local VM, one run
  over the 800 ms limit. The pool was kept (user's choice). Deploys and
  restarts, which replace containers cleanly, are not affected.
- The PR summary comment needs `pull-requests: write`. On a pull request
  from a fork the token is read-only, so the comment step fails; it is
  `continue-on-error` and never changes the merge gate result.
