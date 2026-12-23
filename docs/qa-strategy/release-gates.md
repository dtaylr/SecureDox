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
`reports/coverage-unit.xml` (merge gate unit job) and has no threshold.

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
| `tests/chaos/**`          | the chaos scenarios                              |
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

| Scenario                     | Fault                                                        |
| ---------------------------- | ------------------------------------------------------------ |
| `ocr-degradation-latency`    | worker with `OCR_DEGRADATION_RATE=1.0`                       |
| `ocr-vendor-unavailable`     | worker pointed at an OCR vendor that refuses connections     |
| `release-evidence-missing`   | tier gate and scorecard run with no evidence at all          |
| `cross-tenant-access-denied` | one tenant reads another tenant's document; token-less reads |
| `secret-detected`            | a generated token through gitleaks and the scorecard         |
| `queue-outage-during-upload` | Redis stopped during an upload                               |
| `worker-crash-recovery`      | worker SIGKILLed with jobs queued, in flight, or in backoff  |

The scenarios stop, kill and recreate services, so they only run with
`SECUREDOX_CHAOS=1` (the script sets it), and each one restores what it broke.
They run last in the merge gate's evidence job when a PR touches
`extended_chaos`, and last in the release lane on `main`.

A scenario that exposes an unfixed bug is recorded under `known_gaps` in the
catalogue as a strict xfail: it is not evidence, and it fails once the bug is
fixed, so the marker gets removed and the test is added to the evidence. The
two worker job-loss scenarios went through that cycle (fixed in 326dc1d).

The scenarios also pin two observability fixes: a cross-tenant read is
counted as `security_access_denied_total{reason="cross_tenant"}` and alerts
through `CrossTenantAccessAttempt`, and `securedox_job_retries_total` counts
each scheduled retry once.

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
- `extended_chaos` (P2) runs only when a PR touches it, and in the release
  lane. See "Chaos scenarios" below.
- `performance_regression` runs the k6 smoke profile (3 users, 20 s) on
  shared CI runners, so its p95 is noisier than a dedicated environment.
  The release lane runs the longer load profile (on `main` at 326dc1d:
  12,418 requests, p95 125.64 ms, 0% errors, against an 800 ms limit). A
  2-CPU local Docker VM can exceed the limit; judge by the CI artifact.
- The flake rate covers the e2e suite only, which is 3 tests today (one
  spec in three browsers). One flaky test is 33%, over the 2% limit, so the
  rate is a coarse tripwire, not a statistic. It gets meaningful as the
  suite grows.
- Unit coverage is displayed but has no threshold, and
  `scripts/check-coverage-regression.ts` is not run by any workflow.
- Scan results are not uploaded as SARIF, so the repository Security >
  Code scanning tab stays empty; read the `security-evidence` artifact.
- The PR summary comment needs `pull-requests: write`. On a pull request
  from a fork the token is read-only, so the comment step fails; it is
  `continue-on-error` and never changes the merge gate result.
