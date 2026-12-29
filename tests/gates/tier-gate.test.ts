// Cases and conditions for the tier-based merge gate.
// Run: yarn test:gates
//
// Most cases use a small synthetic policy so they do not depend on today's
// path mappings; the "real policy" group checks security/policies/risk-model.yml
// and its consistency with the ruleset and workflows.

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { parse } from "yaml";
import {
  applicableAreas,
  evaluateGate,
  globToRegExp,
  loadRiskPolicy,
  neededReports,
  needsScale,
  needsStack,
  parseRiskPolicy,
  SCALE_REPORTS,
  STACKLESS_REPORTS,
  validateWaivers,
} from "../../scripts/gates/lib/tier-policy.ts";
import type {
  GateReport,
  RiskPolicy,
} from "../../scripts/gates/lib/tier-policy.ts";

const TODAY = "2026-12-17";

const POLICY_YAML = `
risk_tiers:
  P0: { areas: [auth, intake, scans] }
  P1: { areas: [ocr, retries] }
  P2: { areas: [chaos] }
release_thresholds:
  max_p95_upload_latency_ms: 800
  max_error_rate_percent: 1.0
tier_policy:
  P0: { on_fail: block, on_missing: block, waivable: false }
  P1: { on_fail: block, on_missing: warn, waivable: true }
  P2: { on_fail: warn, on_missing: ignore, waivable: true }
merge_gate:
  max_waiver_days: 30
  runtime_paths: [apps/**]
  gate_paths: [security/policies/**]
areas:
  auth:
    owner: AppSec
    paths: [apps/api/auth.py, tests/security/**]
    evidence:
      - { kind: junit, report: reports/junit-security.xml, tests: [test_auth] }
      - { kind: playwright, report: tests/reports/security.json, specs: [auth.spec.ts] }
  intake:
    owner: QA
    paths: [apps/web/**]
    evidence:
      - { kind: junit, report: reports/junit-api.xml, tests: [test_intake] }
  scans:
    owner: AppSec
    paths: []
    evidence:
      - { kind: required_check, check: static security gates }
  ocr:
    owner: QA
    paths: [apps/worker/ocr/**]
    evidence:
      - { kind: junit, report: reports/junit-ocr.xml, tests: [tests.ocr] }
  retries:
    owner: SRE
    paths: [apps/worker/main.py]
    evidence: []
  chaos:
    owner: SRE
    paths: [tests/chaos/**]
    evidence:
      - { kind: performance, report: reports/perf.json }
`;

const policy = parseRiskPolicy(POLICY_YAML);

// --- fixture helpers -------------------------------------------------------

type State = "passed" | "failed" | "skipped";

function junit(
  cases: Array<[string, State]>,
  classname = "tests.suite",
): string {
  const body = cases
    .map(([name, state]) => {
      const inner =
        state === "failed"
          ? '<failure message="boom">trace</failure>'
          : state === "skipped"
            ? '<skipped message="no stack"/>'
            : "";
      return `<testcase classname="${classname}" name="${name}" time="0.1">${inner}</testcase>`;
    })
    .join("\n");
  return `<?xml version="1.0"?><testsuites><testsuite name="pytest" tests="${cases.length}">${body}</testsuite></testsuites>`;
}

function playwright(specs: Array<[string, string]>): string {
  return JSON.stringify({
    suites: specs.map(([file, status]) => ({
      title: file,
      file,
      specs: [{ title: "spec", file, tests: [{ status }] }],
      suites: [],
    })),
  });
}

/** One spec file, with a test result per Playwright project (browser). */
function playwrightProjects(
  file: string,
  results: Array<[string, string]>,
): string {
  return JSON.stringify({
    suites: [
      {
        title: file,
        file,
        specs: [
          {
            title: "spec",
            file,
            tests: results.map(([projectName, status]) => ({
              projectName,
              status,
            })),
          },
        ],
        suites: [],
      },
    ],
  });
}

function evidenceRoot(files: Record<string, string>): string {
  const root = mkdtempSync(join(tmpdir(), "tier-gate-"));
  for (const [path, content] of Object.entries(files)) {
    mkdirSync(dirname(join(root, path)), { recursive: true });
    writeFileSync(join(root, path), content);
  }
  return root;
}

const PASSING_P0 = {
  "reports/junit-security.xml": junit(
    [["test_auth", "passed"]],
    "tests.security.test_authentication",
  ),
  "tests/reports/security.json": playwright([["auth.spec.ts", "expected"]]),
  "reports/junit-api.xml": junit(
    [["test_intake", "passed"]],
    "tests.api.test_intake_smoke",
  ),
};

function run(
  files: Record<string, string>,
  changed: string[] | null,
  options: { waivers?: unknown[]; policy?: RiskPolicy; all?: boolean } = {},
): GateReport {
  const activePolicy = options.policy ?? policy;
  const { valid, problems } = validateWaivers(
    options.waivers ?? [],
    activePolicy,
    TODAY,
  );
  return evaluateGate({
    policy: activePolicy,
    applicable: applicableAreas(activePolicy, changed, { all: options.all }),
    root: evidenceRoot(files),
    waivers: valid,
    waiverProblems: problems,
    mode: options.all ? "release" : "pr",
    changedFiles: changed?.length ?? 0,
  });
}

function area(report: GateReport, name: string) {
  const found = report.areas.find((item) => item.name === name);
  assert.ok(found, `area ${name} not in report`);
  return found;
}

const waiver = (overrides: Record<string, unknown> = {}) => ({
  area: "ocr",
  reason: "known OCR fixture drift",
  issue: "https://github.com/example/repo/issues/1",
  owner: "qa-team",
  expires: "2027-01-10",
  ...overrides,
});

// --- policy validation -----------------------------------------------------

describe("policy validation", () => {
  test("a P0 tier that can be waived is refused", () => {
    assert.throws(
      () =>
        parseRiskPolicy(
          POLICY_YAML.replace(
            "P0: { on_fail: block, on_missing: block, waivable: false }",
            "P0: { on_fail: block, on_missing: block, waivable: true }",
          ),
        ),
      /tier_policy\.P0 must be/,
    );
  });

  test("a P0 tier that only warns on missing evidence is refused", () => {
    assert.throws(
      () =>
        parseRiskPolicy(
          POLICY_YAML.replace(
            "P0: { on_fail: block, on_missing: block",
            "P0: { on_fail: block, on_missing: warn",
          ),
        ),
      /tier_policy\.P0 must be/,
    );
  });

  test("an area listed in a tier without an areas entry is refused", () => {
    assert.throws(
      () =>
        parseRiskPolicy(
          POLICY_YAML.replace(
            "P2: { areas: [chaos] }",
            "P2: { areas: [chaos, ghost] }",
          ),
        ),
      /"ghost" is in risk_tiers but has no entry/,
    );
  });

  test("an areas entry that no tier lists is refused", () => {
    assert.throws(
      () =>
        parseRiskPolicy(
          POLICY_YAML.replace("P2: { areas: [chaos] }", "P2: { areas: [] }"),
        ),
      /areas\.chaos is not listed under any risk tier/,
    );
  });

  test("an area listed under two tiers is refused", () => {
    assert.throws(
      () =>
        parseRiskPolicy(
          POLICY_YAML.replace(
            "P2: { areas: [chaos] }",
            "P2: { areas: [chaos, auth] }",
          ),
        ),
      /"auth" is listed under more than one tier/,
    );
  });

  test("an unknown evidence kind is refused", () => {
    assert.throws(
      () =>
        parseRiskPolicy(
          POLICY_YAML.replace("kind: performance", "kind: vibes"),
        ),
      /unknown evidence kind "vibes"/,
    );
  });

  test("junit evidence without test selectors is refused", () => {
    assert.throws(
      () =>
        parseRiskPolicy(POLICY_YAML.replace("tests: [tests.ocr]", "tests: []")),
      /junit evidence needs report and a non-empty tests list/,
    );
  });
});

// --- globs -----------------------------------------------------------------

describe("path globs", () => {
  test("** crosses directories, * does not", () => {
    assert.ok(
      globToRegExp("apps/api/**").test("apps/api/app/core/security.py"),
    );
    assert.ok(globToRegExp("apps/*.py").test("apps/main.py"));
    assert.ok(!globToRegExp("apps/*.py").test("apps/api/main.py"));
  });

  test("a leading **/ also matches at the root", () => {
    assert.ok(globToRegExp("**/Dockerfile").test("Dockerfile"));
    assert.ok(globToRegExp("**/Dockerfile").test("apps/api/Dockerfile"));
  });

  test("dots are literal, not wildcards", () => {
    assert.ok(!globToRegExp("package.json").test("packageXjson"));
  });
});

// --- applicability ---------------------------------------------------------

describe("which areas a pull request touches", () => {
  test("a docs-only change touches no area and skips the stack", () => {
    const applicable = applicableAreas(policy, ["README.md", "docs/guide.md"]);
    assert.equal(applicable.size, 0);
    assert.equal(needsStack(policy, applicable), false);
  });

  test("any runtime change applies every P0 area, plus the P1/P2 areas whose paths match", () => {
    const applicable = applicableAreas(policy, ["apps/worker/ocr/engine.py"]);
    assert.deepEqual([...applicable.keys()].sort(), [
      "auth",
      "intake",
      "ocr",
      "scans",
    ]);
    assert.equal(needsStack(policy, applicable), true);
  });

  test("a P1/P2 area applies only when its own paths change", () => {
    const applicable = applicableAreas(policy, ["apps/web/src/main.tsx"]);
    assert.ok(!applicable.has("ocr"));
    assert.ok(!applicable.has("retries"));
  });

  test("a change selects only the reports its applicable areas read", () => {
    const applicable = applicableAreas(policy, ["apps/worker/ocr/engine.py"]);
    assert.deepEqual(neededReports(policy, applicable), [
      "reports/junit-api.xml",
      "reports/junit-ocr.xml",
      "reports/junit-security.xml",
      "tests/reports/security.json",
    ]);
    assert.deepEqual(
      neededReports(policy, applicableAreas(policy, ["docs/guide.md"])),
      [],
    );
  });

  test("an area whose only evidence is a k6 summary still starts the stack", () => {
    // k6 runs against the stack, so a performance-only change must start it.
    // Before, only junit and playwright evidence did, so a change to the k6
    // script itself never produced the k6 summary.
    const applicable = applicableAreas(policy, ["tests/chaos/scenario.sh"]);
    assert.deepEqual([...applicable.keys()], ["chaos"]);
    assert.deepEqual(neededReports(policy, applicable), ["reports/perf.json"]);
    assert.equal(needsStack(policy, applicable), true);
  });

  test("the unit report alone does not start the stack", () => {
    const unitOnly = parseRiskPolicy(
      POLICY_YAML.replace("P2: { areas: [", "P2: { areas: [unitonly, ").replace(
        "      - { kind: performance, report: reports/perf.json }\n",
        "      - { kind: performance, report: reports/perf.json }\n" +
          "  unitonly:\n" +
          "    owner: QA\n" +
          "    paths: [tools/unit/**]\n" +
          "    evidence:\n" +
          "      - { kind: junit, report: reports/junit-unit.xml, tests: [t] }\n",
      ),
    );
    const applicable = applicableAreas(unitOnly, ["tools/unit/a.py"]);
    assert.deepEqual([...applicable.keys()], ["unitonly"]);
    assert.ok(STACKLESS_REPORTS.has("reports/junit-unit.xml"));
    assert.equal(needsStack(unitOnly, applicable), false);
  });

  test("changing the gate itself applies every P0 area", () => {
    const applicable = applicableAreas(policy, [
      "security/policies/waivers.yml",
    ]);
    assert.deepEqual([...applicable.keys()].sort(), [
      "auth",
      "intake",
      "scans",
    ]);
  });

  test("an unknown diff fails closed and applies every area", () => {
    assert.equal(applicableAreas(policy, null).size, policy.areas.length);
  });

  test("the release lane applies every area", () => {
    assert.equal(
      applicableAreas(policy, [], { all: true }).size,
      policy.areas.length,
    );
  });
});

// --- P0 decisions ----------------------------------------------------------

describe("P0: must not fail, cannot be waived", () => {
  test("all P0 evidence passing lets the merge through", () => {
    const report = run(PASSING_P0, ["apps/api/auth.py"]);
    assert.equal(report.decision, "PASS");
    assert.equal(area(report, "auth").status, "passed");
  });

  test("one failing P0 test blocks the merge", () => {
    const report = run(
      {
        ...PASSING_P0,
        "reports/junit-api.xml": junit(
          [["test_intake", "failed"]],
          "tests.api.test_intake_smoke",
        ),
      },
      ["apps/web/src/main.tsx"],
    );
    assert.equal(report.decision, "BLOCK");
    assert.equal(area(report, "intake").result, "block");
    assert.match(
      report.blockers.join("\n"),
      /P0 intake failed: "test_intake": 1 of 1 failed/,
    );
  });

  test("P0 tests that were all skipped count as missing, not passed, and block", () => {
    const report = run(
      {
        ...PASSING_P0,
        "reports/junit-security.xml": junit([["test_auth", "skipped"]]),
      },
      ["apps/api/auth.py"],
    );
    assert.equal(area(report, "auth").status, "missing");
    assert.equal(report.decision, "BLOCK");
    assert.match(
      report.blockers.join("\n"),
      /all 1 matching test\(s\) skipped/,
    );
  });

  test("a missing P0 report blocks", () => {
    const { "reports/junit-api.xml": _omitted, ...rest } = PASSING_P0;
    const report = run(rest, ["apps/web/src/main.tsx"]);
    assert.equal(area(report, "intake").status, "missing");
    assert.equal(report.decision, "BLOCK");
  });

  test("a P0 selector that matches no test blocks (renamed or deleted test)", () => {
    const report = run(
      {
        ...PASSING_P0,
        "reports/junit-api.xml": junit([["test_something_else", "passed"]]),
      },
      ["apps/web/src/main.tsx"],
    );
    assert.match(report.blockers.join("\n"), /no test matches "test_intake"/);
  });

  test("a failing Playwright spec blocks; a flaky one passes", () => {
    const failing = run(
      {
        ...PASSING_P0,
        "tests/reports/security.json": playwright([
          ["auth.spec.ts", "unexpected"],
        ]),
      },
      ["apps/api/auth.py"],
    );
    assert.equal(area(failing, "auth").status, "failed");
    const flaky = run(
      {
        ...PASSING_P0,
        "tests/reports/security.json": playwright([["auth.spec.ts", "flaky"]]),
      },
      ["apps/api/auth.py"],
    );
    assert.equal(area(flaky, "auth").status, "passed");
  });

  test("with projects, a spec must pass in every named browser", () => {
    const browsers = parseRiskPolicy(
      POLICY_YAML.replace(
        "specs: [auth.spec.ts] }",
        "specs: [auth.spec.ts], projects: [chromium, firefox, webkit] }",
      ),
    );
    const allPass = run(
      {
        ...PASSING_P0,
        "tests/reports/security.json": playwrightProjects("auth.spec.ts", [
          ["chromium", "expected"],
          ["firefox", "expected"],
          ["webkit", "flaky"],
        ]),
      },
      ["apps/api/auth.py"],
      { policy: browsers },
    );
    assert.equal(area(allPass, "auth").status, "passed");

    const webkitNeverRan = run(
      {
        ...PASSING_P0,
        "tests/reports/security.json": playwrightProjects("auth.spec.ts", [
          ["chromium", "expected"],
          ["firefox", "expected"],
        ]),
      },
      ["apps/api/auth.py"],
      { policy: browsers },
    );
    assert.equal(area(webkitNeverRan, "auth").status, "missing");
    assert.match(
      webkitNeverRan.blockers.join("\n"),
      /no test matches "auth\.spec\.ts \[webkit\]"/,
    );

    const firefoxFails = run(
      {
        ...PASSING_P0,
        "tests/reports/security.json": playwrightProjects("auth.spec.ts", [
          ["chromium", "expected"],
          ["firefox", "unexpected"],
          ["webkit", "expected"],
        ]),
      },
      ["apps/api/auth.py"],
      { policy: browsers },
    );
    assert.equal(area(firefoxFails, "auth").status, "failed");
  });

  test("an empty projects list is a policy error", () => {
    assert.throws(
      () =>
        parseRiskPolicy(
          POLICY_YAML.replace(
            "specs: [auth.spec.ts] }",
            "specs: [auth.spec.ts], projects: [] }",
          ),
        ),
      /projects, when given, must be a non-empty list/,
    );
  });

  test("a P0 waiver is ignored and the failure still blocks", () => {
    const report = run(
      {
        ...PASSING_P0,
        "reports/junit-api.xml": junit([["test_intake", "failed"]]),
      },
      ["apps/web/src/main.tsx"],
      { waivers: [waiver({ area: "intake" })] },
    );
    assert.equal(report.decision, "BLOCK");
    assert.match(
      report.warnings.join("\n"),
      /intake is P0, and P0 cannot be waived/,
    );
  });

  test("evidence enforced by another required check is recorded as delegated", () => {
    const report = run(PASSING_P0, ["apps/api/auth.py"]);
    assert.equal(area(report, "scans").status, "delegated");
    assert.equal(area(report, "scans").result, "pass");
  });

  test("areas the change does not touch are not judged, even with failing reports", () => {
    const report = run(
      { "reports/junit-api.xml": junit([["test_intake", "failed"]]) },
      ["docs/guide.md"],
    );
    assert.equal(report.decision, "PASS");
    assert.equal(area(report, "intake").status, "not_applicable");
  });
});

// --- P1 / P2 decisions -----------------------------------------------------

describe("P1: blocks on failure unless waived, warns on missing evidence", () => {
  const ocrFailing = {
    ...PASSING_P0,
    "reports/junit-ocr.xml": junit(
      [["test_x", "failed"]],
      "tests.ocr.test_ocr_validation",
    ),
  };

  test("missing P1 evidence warns but does not block", () => {
    const report = run(PASSING_P0, ["apps/worker/main.py"]);
    assert.equal(area(report, "retries").result, "warn");
    assert.equal(report.decision, "PASS");
    assert.match(
      report.warnings.join("\n"),
      /retries has missing evidence: no automated evidence is defined/,
    );
  });

  test("a failing P1 test blocks", () => {
    const report = run(ocrFailing, ["apps/worker/ocr/engine.py"]);
    assert.equal(area(report, "ocr").result, "block");
    assert.equal(report.decision, "BLOCK");
  });

  test("a valid waiver turns a P1 block into a warning", () => {
    const report = run(ocrFailing, ["apps/worker/ocr/engine.py"], {
      waivers: [waiver()],
    });
    assert.equal(area(report, "ocr").result, "warn");
    assert.equal(area(report, "ocr").waived, true);
    assert.equal(report.decision, "PASS");
    assert.match(report.warnings.join("\n"), /waived until 2027-01-10/);
  });

  const invalid: Array<[string, Record<string, unknown>, RegExp]> = [
    ["expired", { expires: "2026-12-01" }, /expired on 2026-12-01/],
    ["too far ahead", { expires: "2027-06-01" }, /more than 30 days ahead/],
    [
      "issue is not https",
      { issue: "http://example.com/1" },
      /issue must be an https link/,
    ],
    ["no owner", { owner: "" }, /missing owner/],
    ["unknown area", { area: "nope" }, /unknown area "nope"/],
    ["bad date", { expires: "next week" }, /YYYY-MM-DD/],
  ];
  for (const [label, overrides, message] of invalid) {
    test(`a waiver that is ${label} is ignored, so the failure still blocks`, () => {
      const report = run(ocrFailing, ["apps/worker/ocr/engine.py"], {
        waivers: [waiver(overrides)],
      });
      assert.equal(report.decision, "BLOCK");
      assert.match(report.warnings.join("\n"), message);
    });
  }
});

describe("P2: tracked, never blocks", () => {
  test("a failing P2 result warns and the merge passes", () => {
    const report = run(
      { "reports/perf.json": JSON.stringify({ p95_upload_latency_ms: 950 }) },
      ["tests/chaos/a.sh"],
    );
    assert.equal(area(report, "chaos").status, "failed");
    assert.equal(area(report, "chaos").result, "warn");
    assert.equal(report.decision, "PASS");
  });

  test("missing P2 evidence is ignored", () => {
    const report = run({}, ["tests/chaos/a.sh"]);
    assert.equal(area(report, "chaos").result, "ignore");
    assert.equal(report.warnings.length, 0);
  });
});

describe("visibility", () => {
  test("a failing test no area claims is reported as a warning", () => {
    const report = run(
      {
        ...PASSING_P0,
        "reports/junit-api.xml": junit(
          [
            ["test_intake", "passed"],
            ["test_patch_review", "failed"],
          ],
          "tests.api.mod",
        ),
      },
      ["apps/web/src/main.tsx"],
    );
    assert.equal(report.decision, "PASS");
    assert.match(
      report.warnings.join("\n"),
      /Failing test not tied to any risk area: tests\.api\.mod\.test_patch_review/,
    );
  });
});

// --- the real policy, ruleset and workflows --------------------------------

describe("real policy", () => {
  const real = loadRiskPolicy("security/policies/risk-model.yml");
  const ruleset = JSON.parse(
    readFileSync(".github/rulesets/main.json", "utf8"),
  ) as {
    rules: Array<{
      type: string;
      parameters?: { required_status_checks?: Array<{ context: string }> };
    }>;
  };
  const required = new Set(
    ruleset.rules
      .find((rule) => rule.type === "required_status_checks")
      ?.parameters?.required_status_checks?.map((check) => check.context) ?? [],
  );

  test("loads and keeps P0 non-waivable and blocking", () => {
    assert.deepEqual(real.tierRules.P0, {
      on_fail: "block",
      on_missing: "block",
      waivable: false,
    });
  });

  test("the waivers file is valid and every waiver in it is honoured", () => {
    const raw = parse(
      readFileSync("security/policies/waivers.yml", "utf8"),
    ) as { waivers: unknown[] };
    const { problems } = validateWaivers(
      raw.waivers,
      real,
      new Date().toISOString().slice(0, 10),
    );
    assert.deepEqual(problems, []);
  });

  test("the ruleset requires the merge gate", () => {
    assert.ok(required.has("merge gate"));
  });

  test("every check the policy delegates to is required by the ruleset", () => {
    const delegated = real.areas.flatMap((item) =>
      item.evidence.flatMap((evidence) =>
        evidence.kind === "required_check" ? [evidence.check] : [],
      ),
    );
    for (const check of delegated)
      assert.ok(
        required.has(check),
        `"${check}" is not a required check in the ruleset`,
      );
  });

  test("every required check is a real job name, so no PR waits forever on a check that never reports", () => {
    const jobNames = new Set<string>();
    for (const file of readdirSync(".github/workflows")) {
      const workflow = parse(
        readFileSync(join(".github/workflows", file), "utf8"),
      ) as {
        jobs?: Record<string, { name?: string }>;
      };
      for (const [id, job] of Object.entries(workflow.jobs ?? {}))
        jobNames.add(job.name ?? id);
    }
    for (const check of required)
      assert.ok(
        jobNames.has(check),
        `required check "${check}" matches no workflow job name`,
      );
  });

  test("a docs-only PR touches no area", () => {
    assert.equal(
      applicableAreas(real, ["README.md", "docs/qa-strategy/release-gates.md"])
        .size,
      0,
    );
  });

  test("an auth change applies every P0 area and names authentication directly", () => {
    const applicable = applicableAreas(real, ["apps/api/app/core/security.py"]);
    for (const item of real.areas.filter(
      (candidate) => candidate.tier === "P0",
    )) {
      assert.ok(applicable.has(item.name), `${item.name} should apply`);
    }
    assert.match(
      applicable.get("authentication")?.join(" ") ?? "",
      /touches apps\/api\/app\/core\/security\.py/,
    );
  });

  test("a web change also applies the browser P1/P2 areas", () => {
    const applicable = applicableAreas(real, ["apps/web/src/main.tsx"]);
    assert.ok(applicable.has("cross_browser_smoke"));
    assert.ok(applicable.has("visual_regression"));
  });

  test("a chaos harness change applies extended_chaos and needs the stack", () => {
    const applicable = applicableAreas(real, [
      "tests/chaos/test_queue_outage.py",
    ]);
    assert.deepEqual([...applicable.keys()], ["extended_chaos"]);
    assert.equal(needsStack(real, applicable), true);
  });

  test("a k6 script change runs the k6 smoke and nothing else", () => {
    const applicable = applicableAreas(real, [
      "tests/performance/k6/upload.js",
    ]);
    assert.deepEqual([...applicable.keys()], ["performance_regression"]);
    assert.deepEqual(neededReports(real, applicable), [
      "reports/performance-summary.json",
    ]);
    assert.equal(needsStack(real, applicable), true);
  });

  test("every report the policy names has a selected suite in merge-gate.yml", () => {
    // The evidence job runs a suite only when the plan lists its report, so
    // a report with no run_suite line (or chaos step) would never be written
    // and its areas would fail on missing evidence.
    const workflow = readFileSync(".github/workflows/merge-gate.yml", "utf8");
    const suites = new Set(
      [...workflow.matchAll(/^\s*run_suite (\S+) /gm)].map((m) => m[1]),
    );
    const steps = new Set(
      [...workflow.matchAll(/outputs\.reports\), ',(\S+?),'\)/g)].map(
        (m) => m[1],
      ),
    );
    const named = new Set(
      real.areas.flatMap((area) =>
        area.evidence.flatMap((evidence) =>
          evidence.kind === "required_check" ? [] : [evidence.report],
        ),
      ),
    );
    for (const report of named) {
      // The scale profile is nightly only; the next test covers it.
      if (STACKLESS_REPORTS.has(report) || SCALE_REPORTS.has(report)) continue;
      assert.ok(
        suites.has(report) || steps.has(report),
        `no suite in merge-gate.yml writes ${report}`,
      );
    }
    for (const report of [...suites, ...steps])
      assert.ok(
        named.has(report),
        `merge-gate.yml selects ${report}, but no area reads it`,
      );
  });

  describe("the slow P2 suites stay off pull requests but still run", () => {
    const workflow = (file: string) =>
      readFileSync(join(".github/workflows", file), "utf8");
    // Whole-suite calls only: the script name at the end of a line.
    const FULL_CHAOS = /\.\/tests\/chaos\/run-scenarios\.sh$/m;

    test("the scale profile runs nightly, never on a pull request", () => {
      const nightly = workflow("scale-nightly.yml");
      assert.match(nightly, /^\s+- cron: /m);
      assert.match(nightly, /\.\/tests\/scale\/run-scale\.sh$/m);
      assert.ok(!workflow("merge-gate.yml").includes("run-scale.sh"));
    });

    test("every chaos scenario runs on main; a pull request runs only scenarios the policy names", () => {
      const { jobs } = parse(workflow("release-gates.yml"));
      const runs = (job: string): string[] =>
        jobs[job].steps.map((step: { run?: string }) => step.run ?? "");
      // Every shard of the split runs, or some scenarios silently would not.
      const total = jobs["release-chaos"].env.SHARDS;
      assert.ok(total > 0);
      assert.deepEqual(
        jobs["release-chaos"].strategy.matrix.shard,
        Array.from({ length: total }, (_, index) => index + 1),
      );
      assert.ok(
        runs("release-chaos").includes(
          './tests/chaos/run-scenarios.sh --shard "$SHARD/$SHARDS"',
        ),
      );
      // And the decision waits for all of them and reads them.
      assert.ok(jobs["release-readiness"].needs.includes("release-chaos"));
      assert.ok(
        runs("release-readiness").some((run) =>
          run.includes(`merge_junit.py --expect ${total} `),
        ),
      );
      const mergeGate = workflow("merge-gate.yml");
      assert.doesNotMatch(mergeGate, FULL_CHAOS);
      const selected =
        /run-scenarios\.sh -k "([^"]+)"/.exec(mergeGate)?.[1]?.split(" or ") ??
        [];
      assert.ok(selected.length > 0, "no critical scenario is selected");
      // A renamed scenario would silently select nothing.
      const chaos = real.areas.find((area) => area.name === "extended_chaos");
      const known = (chaos?.evidence ?? []).flatMap((evidence) =>
        evidence.kind === "junit" ? evidence.tests : [],
      );
      for (const name of selected)
        assert.ok(
          known.includes(name),
          `${name} is not extended_chaos evidence`,
        );
    });

    test("the release decision fails closed when its evidence job failed", () => {
      const steps: {
        name?: string;
        if?: string;
        "continue-on-error"?: boolean;
      }[] = parse(workflow("release-gates.yml")).jobs["release-readiness"]
        .steps;
      const guard = steps.find((step) => step.name?.startsWith("Fail closed"));
      assert.match(
        guard?.if ?? "",
        /needs\.release-evidence\.result != 'success'/,
      );
      assert.ok(steps.every((step) => !step["continue-on-error"]));
    });

    test("neither the chaos job nor the dashboard can block a merge", () => {
      const jobs = (
        parse(workflow("merge-gate.yml")) as {
          jobs: Record<
            string,
            {
              needs?: string | string[];
              steps: { name?: string; if?: string }[];
            }
          >;
        }
      ).jobs;
      const failClosed = (jobs.gate?.steps ?? []).filter((step) =>
        step.name?.startsWith("Fail closed"),
      );
      assert.ok(failClosed.length > 0);
      for (const step of failClosed)
        assert.ok(!step.if?.includes("needs.chaos"), step.name);
      assert.ok(!jobs.gate?.needs?.includes("dashboard"));
    });
  });

  test("a runbook-only change applies nothing and needs no stack", () => {
    const applicable = applicableAreas(real, [
      "docs/sre-runbooks/intake-queue-outage.md",
    ]);
    assert.equal(applicable.size, 0);
    assert.equal(needsStack(real, applicable), false);
    assert.equal(needsScale(real, applicable), false);
  });

  test("a worker change selects the scale profile and the edge checks", () => {
    const applicable = applicableAreas(real, [
      "apps/worker/worker/processor.py",
    ]);
    assert.ok(applicable.has("scale_resilience"));
    const reports = neededReports(real, applicable);
    assert.ok(reports.includes("reports/junit-scale.xml"));
    assert.ok(reports.includes("reports/junit-edge.xml"));
    assert.equal(needsScale(real, applicable), true);
  });

  test("an nginx config change selects the scale area", () => {
    const applicable = applicableAreas(real, [
      "infra/docker/nginx/default.conf.template",
    ]);
    assert.ok(applicable.has("scale_resilience"));
    assert.equal(needsScale(real, applicable), true);
  });

  test("a web-only change does not pay for the scale profile", () => {
    const applicable = applicableAreas(real, ["apps/web/src/main.tsx"]);
    assert.equal(applicable.has("scale_resilience"), false);
    assert.equal(needsScale(real, applicable), false);
  });

  test("scale_resilience is P2: a failing scale run warns, never blocks", () => {
    assert.equal(
      real.areas.find((area) => area.name === "scale_resilience")?.tier,
      "P2",
    );
    assert.deepEqual([...SCALE_REPORTS], ["reports/junit-scale.xml"]);
  });
});

// --- CLI -------------------------------------------------------------------

describe("CLI", () => {
  const cli = "scripts/gates/tier-gate.ts";
  const node = (args: string[], env: Record<string, string> = {}) =>
    spawnSync(
      process.execPath,
      ["--experimental-strip-types", "--no-warnings", cli, ...args],
      {
        encoding: "utf8",
        env: {
          ...process.env,
          GATE_TODAY: TODAY,
          GITHUB_STEP_SUMMARY: "",
          ...env,
        },
      },
    );
  const workdir = () => {
    const dir = mkdtempSync(join(tmpdir(), "tier-cli-"));
    writeFileSync(join(dir, "policy.yml"), POLICY_YAML);
    writeFileSync(join(dir, "waivers.yml"), "waivers: []\n");
    return dir;
  };

  test("plan writes needs_stack, applicable_areas and reports for the workflow", () => {
    const dir = workdir();
    const output = join(dir, "github-output");
    writeFileSync(output, "");
    const result = node(
      [
        "plan",
        "--files",
        "apps/api/auth.py",
        "--policy",
        join(dir, "policy.yml"),
        "--output",
        join(dir, "plan.json"),
      ],
      { GITHUB_OUTPUT: output },
    );
    assert.equal(result.status, 0, result.stderr);
    const plan = JSON.parse(readFileSync(join(dir, "plan.json"), "utf8"));
    assert.equal(
      readFileSync(output, "utf8"),
      `needs_stack=true\nneeds_scale=false\n` +
        `applicable_areas=${Object.keys(plan.applicable).join(",")}\n` +
        `reports=${plan.reports.join(",")}\n`,
    );
    assert.ok(Object.keys(plan.applicable).includes("auth"));
    assert.ok(plan.reports.includes("reports/junit-security.xml"));
  });

  test("plan writes an empty applicable_areas when nothing applies", () => {
    const dir = workdir();
    const output = join(dir, "github-output");
    writeFileSync(output, "");
    const result = node(
      [
        "plan",
        "--files",
        "docs/readme.md",
        "--policy",
        join(dir, "policy.yml"),
        "--output",
        join(dir, "plan.json"),
      ],
      { GITHUB_OUTPUT: output },
    );
    assert.equal(result.status, 0, result.stderr);
    assert.equal(
      readFileSync(output, "utf8"),
      "needs_stack=false\nneeds_scale=false\napplicable_areas=\nreports=\n",
    );
  });

  test("evaluate exits 1 on BLOCK, 0 with --no-fail, and writes JSON and Markdown", () => {
    const dir = workdir();
    const common = [
      "--files",
      "apps/api/auth.py",
      "--policy",
      join(dir, "policy.yml"),
      "--waivers",
      join(dir, "waivers.yml"),
      "--root",
      dir,
    ];
    const blocked = node([
      "evaluate",
      ...common,
      "--output",
      join(dir, "gate.json"),
    ]);
    assert.equal(blocked.status, 1, blocked.stderr);
    assert.equal(
      JSON.parse(readFileSync(join(dir, "gate.json"), "utf8")).decision,
      "BLOCK",
    );
    const gateMd = readFileSync(join(dir, "gate.md"), "utf8");
    assert.match(gateMd, /## 🔴 Merge gate: BLOCK/);
    assert.match(gateMd, /^Legend: 🟢 passed · 🟠 warning/m);
    assert.match(gateMd, /\| 🔴 \*\*BLOCK\*\* \|/);
    // An area the change does not touch reads "not needed", never "pass".
    assert.match(gateMd, /\| not applicable \| ⚪ not needed \|/);
    assert.doesNotMatch(gateMd, /\| not applicable \| 🟢 pass \|/);
    const advisory = node([
      "evaluate",
      ...common,
      "--output",
      join(dir, "gate2.json"),
      "--no-fail",
    ]);
    assert.equal(advisory.status, 0, advisory.stderr);
  });

  test("an unreadable waivers file fails closed", () => {
    const dir = workdir();
    writeFileSync(join(dir, "waivers.yml"), "waivers: not-a-list\n");
    const result = node([
      "evaluate",
      "--files",
      "docs/a.md",
      "--policy",
      join(dir, "policy.yml"),
      "--waivers",
      join(dir, "waivers.yml"),
      "--output",
      join(dir, "g.json"),
    ]);
    assert.equal(result.status, 1);
    assert.match(result.stderr, /must contain a "waivers" list/);
  });

  test("an invalid policy fails closed", () => {
    const dir = workdir();
    writeFileSync(
      join(dir, "policy.yml"),
      POLICY_YAML.replace("waivable: false", "waivable: true"),
    );
    const result = node([
      "plan",
      "--files",
      "docs/a.md",
      "--policy",
      join(dir, "policy.yml"),
      "--output",
      join(dir, "p.json"),
    ]);
    assert.equal(result.status, 1);
    assert.match(result.stderr, /Invalid risk model/);
  });
});
