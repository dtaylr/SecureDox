// Cases for the gate freeze (scripts/gates/freeze.ts, scripts/gates/lib/freeze.ts).
// Run: yarn test:gates

import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { weakenings } from "../../scripts/gates/lib/freeze.ts";
import type { Snapshot } from "../../scripts/gates/lib/freeze.ts";

// --- weakenings ------------------------------------------------------------

const base = (): Snapshot => ({
  areas: {
    auth: {
      tier: "P0",
      evidence: ["junit r.xml", "junit r.xml :: test test_login"],
    },
    chaos: { tier: "P2", evidence: [] },
  },
  tier_policy: {
    P0: { on_fail: "block", on_missing: "block", waivable: false },
    P1: { on_fail: "block", on_missing: "warn", waivable: true },
  },
  release_thresholds: {
    max_error_rate_percent: 1,
    critical_path_pass_rate_percent: 100,
  },
  max_waiver_days: 30,
  runtime_paths: ["apps/**"],
  gate_paths: ["security/policies/**"],
  waivers: 0,
  required_checks: ["lint and typecheck", "merge gate"],
  ruleset_rules: ["pull_request", "required_status_checks"],
  workflow_jobs: { ".github/workflows/ci.yml": ["merge gate", "unit"] },
  continue_on_error: { ".github/workflows/ci.yml": 1 },
});

const weakerBy = (change: (s: Snapshot) => void): string[] => {
  const after = base();
  change(after);
  return weakenings(base(), after);
};

describe("weakenings", () => {
  test("an identical snapshot is not weaker", () => {
    assert.deepEqual(weakenings(base(), base()), []);
  });

  test("strengthening is not a weakening", () => {
    assert.deepEqual(
      weakerBy((s) => {
        s.areas.chaos = { tier: "P1", evidence: ["junit c.xml"] };
        s.areas.audit = { tier: "P0", evidence: [] };
        s.release_thresholds.max_error_rate_percent = 0.5;
        s.required_checks.push("platform and iac checks");
        s.workflow_jobs[".github/workflows/ci.yml"].push("new job");
        s.tier_policy.P1.on_missing = "block";
      }),
      [],
    );
  });

  const cases: [string, (s: Snapshot) => void, RegExp][] = [
    [
      "an area is removed",
      (s) => delete s.areas.auth,
      /risk area auth was removed/,
    ],
    [
      "an area drops a tier",
      (s) => (s.areas.auth.tier = "P1"),
      /auth moved from P0 to P1/,
    ],
    [
      "an evidence test is removed",
      (s) => s.areas.auth.evidence.pop(),
      /lost evidence: .*test_login/,
    ],
    [
      "on_fail loosens",
      (s) => (s.tier_policy.P0.on_fail = "warn"),
      /P0.on_fail loosened from block to warn/,
    ],
    [
      "on_missing loosens",
      (s) => (s.tier_policy.P1.on_missing = "ignore"),
      /P1.on_missing loosened/,
    ],
    [
      "a tier becomes waivable",
      (s) => (s.tier_policy.P0.waivable = true),
      /P0 became waivable/,
    ],
    [
      "a max threshold rises",
      (s) => (s.release_thresholds.max_error_rate_percent = 5),
      /max_error_rate_percent raised/,
    ],
    [
      "a pass rate falls",
      (s) => (s.release_thresholds.critical_path_pass_rate_percent = 90),
      /pass_rate_percent lowered/,
    ],
    [
      "a threshold is removed",
      (s) => delete s.release_thresholds.max_error_rate_percent,
      /max_error_rate_percent was removed/,
    ],
    [
      "waivers last longer",
      (s) => (s.max_waiver_days = 90),
      /max_waiver_days raised from 30 to 90/,
    ],
    [
      "a runtime path is dropped",
      (s) => (s.runtime_paths = []),
      /runtime_paths lost apps/,
    ],
    [
      "a gate path is dropped",
      (s) => (s.gate_paths = []),
      /gate_paths lost security/,
    ],
    [
      "a waiver is added",
      (s) => (s.waivers = 1),
      /waivers.yml grew from 0 to 1/,
    ],
    [
      "a required check is removed",
      (s) => s.required_checks.pop(),
      /"merge gate" was removed/,
    ],
    [
      "a ruleset rule is removed",
      (s) => s.ruleset_rules.shift(),
      /rule pull_request was removed/,
    ],
    [
      "a workflow job is removed",
      (s) => s.workflow_jobs[".github/workflows/ci.yml"].pop(),
      /lost job "unit"/,
    ],
    [
      "a workflow is removed",
      (s) => delete s.workflow_jobs[".github/workflows/ci.yml"],
      /ci.yml was removed/,
    ],
    [
      "continue-on-error is added",
      (s) => (s.continue_on_error[".github/workflows/ci.yml"] = 2),
      /1 more continue-on-error/,
    ],
  ];
  for (const [name, change, expected] of cases) {
    test(`flags it when ${name}`, () => {
      const found = weakerBy(change);
      assert.equal(found.length, 1, found.join("\n"));
      assert.match(found[0], expected);
    });
  }
});

// --- CLI -------------------------------------------------------------------

const RISK_MODEL = `version: 1
risk_tiers:
  P0: { areas: [auth] }
  P1: { areas: [] }
  P2: { areas: [] }
release_thresholds: { max_error_rate_percent: 1 }
tier_policy:
  P0: { on_fail: block, on_missing: block, waivable: false }
merge_gate: { max_waiver_days: 30, runtime_paths: [apps/**], gate_paths: [security/policies/**] }
areas:
  auth:
    owner: AppSec
    paths: [apps/auth.py]
    evidence:
      - { kind: junit, report: reports/junit.xml, tests: [test_login, test_logout] }
`;

const freezeCli = join(process.cwd(), "scripts/gates/freeze.ts");

function repo(): string {
  const dir = mkdtempSync(join(tmpdir(), "gate-freeze-"));
  const files: Record<string, string> = {
    "security/policies/risk-model.yml": RISK_MODEL,
    "security/policies/waivers.yml": "waivers: []\n",
    ".github/workflows/ci.yml":
      "jobs:\n  gate:\n    name: merge gate\n    steps: [{ run: echo }]\n",
    "package.json": JSON.stringify({
      scripts: { test: "node t.js" },
      dependencies: { a: "1" },
    }),
    "apps/auth.py": "x = 1\n",
  };
  for (const [path, content] of Object.entries(files)) {
    mkdirSync(dirname(join(dir, path)), { recursive: true });
    writeFileSync(join(dir, path), content);
  }
  execFileSync("git", ["init", "-q"], { cwd: dir });
  return dir;
}

const run = (dir: string, ...args: string[]) =>
  spawnSync(
    process.execPath,
    [
      "--experimental-strip-types",
      "--no-warnings",
      freezeCli,
      ...args,
      "--root",
      dir,
    ],
    {
      encoding: "utf8",
      env: { ...process.env, GATE_TODAY: "2026-12-22", GITHUB_ACTIONS: "" },
    },
  );

const edit = (dir: string, path: string, change: (text: string) => string) =>
  writeFileSync(join(dir, path), change(readFileSync(join(dir, path), "utf8")));

describe("CLI", () => {
  test("check fails closed without a baseline", () => {
    const result = run(repo(), "check");
    assert.equal(result.status, 1);
    assert.match(result.stderr, /gate-freeze.json is missing/);
  });

  test("update then check passes, and unprotected files are ignored", () => {
    const dir = repo();
    assert.equal(run(dir, "update").status, 0);
    edit(dir, "apps/auth.py", (t) => `${t}y = 2\n`);
    edit(dir, "package.json", (t) => t.replace('"a":"1"', '"a":"2"'));
    const result = run(dir, "check");
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /4 protected files match/);
  });

  test("any change to a protected file fails check, strengthening included", () => {
    const dir = repo();
    run(dir, "update");
    edit(dir, "security/policies/risk-model.yml", (t) =>
      t.replace("test_logout]", "test_logout, test_mfa]"),
    );
    const result = run(dir, "check");
    assert.equal(result.status, 1);
    assert.match(
      result.stderr,
      /changed {2}security\/policies\/risk-model.yml/,
    );
    assert.doesNotMatch(result.stderr, /weaken a gate/);
  });

  test("check names the weakening, and catches a new or removed gate file", () => {
    const dir = repo();
    run(dir, "update");
    edit(dir, "security/policies/risk-model.yml", (t) =>
      t.replace(", test_logout", ""),
    );
    edit(dir, "package.json", (t) => t.replace("node t.js", "true"));
    writeFileSync(join(dir, ".github/workflows/new.yml"), "jobs: {}\n");
    const result = run(dir, "check");
    assert.equal(result.status, 1);
    assert.match(result.stderr, /changed {2}package.json#scripts/);
    assert.match(result.stderr, /added {4}.github\/workflows\/new.yml/);
    assert.match(result.stderr, /lost evidence: .*test_logout/);
  });

  test("a new scanner ignore or config file fails check, in any folder", () => {
    const dir = repo();
    run(dir, "update");
    const files = [
      ".gitleaksignore",
      ".semgrepignore",
      ".trivyignore",
      "apps/.semgrepignore",
      ".checkov.yaml",
    ];
    for (const file of files) writeFileSync(join(dir, file), "apps/\n");
    const result = run(dir, "check");
    assert.equal(result.status, 1);
    for (const file of files) {
      assert.ok(result.stderr.includes(`added    ${file}\n`), result.stderr);
    }
  });

  test("update refuses a weakening without an approval, and records one with it", () => {
    const dir = repo();
    run(dir, "update");
    edit(dir, ".github/workflows/ci.yml", () => "jobs: {}\n");

    const refused = run(dir, "update");
    assert.equal(refused.status, 1);
    assert.match(refused.stderr, /lost job "merge gate"/);
    assert.equal(
      run(dir, "check").status,
      1,
      "a refused update must not touch the baseline",
    );

    const approved = run(
      dir,
      "update",
      "--allow-weakening",
      "owner approved: job retired",
    );
    assert.equal(approved.status, 0, approved.stderr);
    const baseline = JSON.parse(
      readFileSync(join(dir, "security/policies/gate-freeze.json"), "utf8"),
    );
    assert.deepEqual(baseline.approvals, [
      {
        date: "2026-12-22",
        reason: "owner approved: job retired",
        weakenings: ['workflow .github/workflows/ci.yml lost job "merge gate"'],
      },
    ]);
    assert.equal(run(dir, "check").status, 0);
  });
});
