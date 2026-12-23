// Cases for the release readiness scorecard (scripts/release-readiness.ts),
// the flake summary (scripts/check-flake-rate.ts), and the workflow wiring
// that runs them.
// Run: yarn test:gates
//
// The scorecard reads fixed evidence paths relative to its working
// directory, so each case builds a temporary directory with only the
// evidence it needs and runs the script there.

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { parse } from "yaml";

// yarn test:gates runs from the repository root, as freeze.test.ts assumes.
const ROOT = process.cwd();
const SCORECARD = join(ROOT, "scripts/release-readiness.ts");
const FLAKE = join(ROOT, "scripts/check-flake-rate.ts");

type Readiness = {
  release_decision: "GO" | "NO-GO" | "ADVISORY";
  lane: "release" | "pr";
  quality: {
    critical_path_pass_rate: string;
    critical_path_tests: string;
    critical_path_missing_suites: string[];
    contract_tests: string;
    flake_rate: string;
    skipped_tests: number;
  };
  blockers: string[];
  warnings: string[];
  not_collected: Array<{ item: string; checked_by: string }>;
};

const junit = (tests: number, failures = 0, skipped = 0) =>
  `<?xml version="1.0"?><testsuites><testsuite name="t" tests="${tests}" failures="${failures}" errors="0" skipped="${skipped}"></testsuite></testsuites>`;

const playwright = (
  stats: Record<string, number>,
  retries = 0,
  suites: unknown[] = [],
) =>
  JSON.stringify({
    config: { projects: [{ name: "chromium", retries }] },
    stats,
    suites,
  });

const securitySpec = (title: string, status: string) => ({
  title,
  specs: [
    { title, ok: status === "passed", tests: [{ results: [{ status }] }] },
  ],
});

const sarif = (results = 0) =>
  JSON.stringify({
    runs: [
      { results: Array.from({ length: results }, () => ({ level: "error" })) },
    ],
  });

/** Every piece of evidence the release lane requires, all passing. */
function fullEvidence(): Record<string, string> {
  return {
    "reports/junit-api.xml": junit(16),
    "reports/junit-db.xml": junit(8),
    "reports/junit-security.xml": junit(5),
    "reports/junit-ocr.xml": junit(8),
    "reports/junit-contract.xml": junit(3),
    "tests/reports/playwright-results.json": playwright({
      expected: 3,
      unexpected: 0,
      skipped: 0,
      flaky: 0,
    }),
    "tests/reports/security-playwright-results.json": playwright(
      { expected: 3, unexpected: 0, skipped: 0 },
      0,
      [
        securitySpec("authorization-idor", "passed"),
        securitySpec("log-redaction", "passed"),
        securitySpec("upload-validation", "passed"),
      ],
    ),
    "reports/gitleaks.sarif": sarif(),
    "reports/semgrep.sarif": sarif(),
    "reports/trivy-fs.json": JSON.stringify({ Results: [] }),
    "reports/trivy-images.json": JSON.stringify({ Results: [] }),
    "security/sbom/securedox-source.cdx.json": "{}",
    "security/sbom/securedox-source.spdx.json": "{}",
    "reports/performance-summary.json": JSON.stringify({
      p95_upload_latency_ms: 30,
      error_rate: "0%",
    }),
    "tests/reports/ocr-quality-summary.json": JSON.stringify({
      p95_ocr_latency_ms: 500,
      status: "passed",
    }),
    "reports/flake-summary.json": JSON.stringify({
      flake_rate: "0.0%",
      retries_enabled: true,
    }),
    "tests/reports/api-smoke.json": JSON.stringify({
      audit_actions: ["DOCUMENT_UPLOADED", "DOCUMENT_SUBMITTED"],
    }),
  };
}

function workdir(files: Record<string, string>): string {
  const dir = mkdtempSync(join(tmpdir(), "release-readiness-"));
  for (const [path, text] of Object.entries(files)) {
    mkdirSync(dirname(join(dir, path)), { recursive: true });
    writeFileSync(join(dir, path), text);
  }
  return dir;
}

function scorecard(
  files: Record<string, string>,
  args: string[] = [],
  env: Record<string, string> = {},
) {
  const dir = workdir(files);
  const result = spawnSync(
    process.execPath,
    ["--experimental-strip-types", "--no-warnings", SCORECARD, ...args],
    {
      cwd: dir,
      encoding: "utf8",
      env: {
        ...process.env,
        GITHUB_STEP_SUMMARY: "",
        GITHUB_ACTIONS: "",
        ...env,
      },
    },
  );
  const readiness = JSON.parse(
    readFileSync(join(dir, "reports/release-readiness.json"), "utf8"),
  ) as Readiness;
  // Read leniently, so a case about the JSON fails on its own assertion,
  // not on a missing Markdown file.
  const markdownPath = join(dir, "reports/release-readiness.md");
  const markdown = existsSync(markdownPath)
    ? readFileSync(markdownPath, "utf8")
    : "";
  return {
    dir,
    status: result.status,
    stdout: result.stdout,
    stderr: result.stderr,
    readiness,
    markdown,
  };
}

describe("release lane (default)", () => {
  test("full passing evidence is GO", () => {
    const run = scorecard(fullEvidence());
    assert.equal(run.status, 0, run.stderr);
    assert.equal(run.readiness.release_decision, "GO");
    assert.equal(run.readiness.lane, "release");
    assert.deepEqual(run.readiness.blockers, []);
    assert.deepEqual(run.readiness.not_collected, []);
  });

  test("no evidence is NO-GO and exits 1; missing evidence is a blocker, never 'not collected'", () => {
    const run = scorecard({});
    assert.equal(run.status, 1);
    assert.equal(run.readiness.release_decision, "NO-GO");
    for (const blocker of [
      "Critical path test evidence is missing",
      "Contract tests are not passing",
      "Secret scan evidence is missing",
      "Container image scan evidence is missing",
      "SBOM is missing",
    ]) {
      assert.ok(
        run.readiness.blockers.includes(blocker),
        `missing blocker: ${blocker}`,
      );
    }
    assert.deepEqual(run.readiness.not_collected, []);
  });

  test("--no-fail keeps NO-GO but exits 0", () => {
    const run = scorecard({}, ["--no-fail"]);
    assert.equal(run.status, 0);
    assert.equal(run.readiness.release_decision, "NO-GO");
  });

  test("missing e2e evidence blocks even when the API suite passed", () => {
    const files = fullEvidence();
    delete files["tests/reports/playwright-results.json"];
    const run = scorecard(files, ["--no-fail"]);
    assert.equal(run.readiness.release_decision, "NO-GO");
    assert.ok(
      run.readiness.blockers.includes("Critical path test evidence is missing"),
    );
    assert.deepEqual(run.readiness.quality.critical_path_missing_suites, [
      "e2e",
    ]);
  });
});

describe("skipped tests are not passes", () => {
  test("an all-skipped JUnit suite counts as missing, not passed", () => {
    const files = fullEvidence();
    files["reports/junit-api.xml"] = junit(16, 0, 16);
    const run = scorecard(files, ["--no-fail"]);
    assert.deepEqual(run.readiness.quality.critical_path_missing_suites, [
      "api",
    ]);
    assert.equal(run.readiness.quality.critical_path_tests, "missing");
    assert.ok(
      run.readiness.blockers.includes("Critical path test evidence is missing"),
    );
  });

  test("the pass rate counts executed tests only", () => {
    const files = fullEvidence();
    // 10 API tests: 4 skipped, 1 failed, 5 passed. Plus 3 e2e and 8 OCR passing.
    files["reports/junit-api.xml"] = junit(10, 1, 4);
    const run = scorecard(files, ["--no-fail"]);
    // executed = 6 + 3 + 8 = 17, failed = 1 -> 94.1%
    assert.equal(run.readiness.quality.critical_path_pass_rate, "94.1%");
    assert.equal(run.readiness.quality.skipped_tests, 4);
  });

  test("an all-skipped Playwright run counts as missing", () => {
    const files = fullEvidence();
    files["tests/reports/playwright-results.json"] = playwright({
      expected: 0,
      unexpected: 0,
      skipped: 3,
    });
    const run = scorecard(files, ["--no-fail"]);
    assert.deepEqual(run.readiness.quality.critical_path_missing_suites, [
      "e2e",
    ]);
  });

  test("a flaky Playwright test counts as executed and passed", () => {
    const files = fullEvidence();
    files["tests/reports/playwright-results.json"] = playwright(
      { expected: 2, unexpected: 0, skipped: 0, flaky: 1 },
      1,
    );
    const run = scorecard(files, ["--no-fail"]);
    assert.equal(run.readiness.quality.critical_path_tests, "passed");
    assert.equal(run.readiness.quality.critical_path_pass_rate, "100%");
  });
});

describe("pr lane", () => {
  test("no evidence is ADVISORY with every item listed as not collected, exit 0 without --no-fail", () => {
    const run = scorecard({}, ["--lane", "pr"]);
    assert.equal(run.status, 0, run.stderr);
    assert.equal(run.readiness.release_decision, "ADVISORY");
    assert.deepEqual(run.readiness.blockers, []);
    assert.deepEqual(run.readiness.warnings, []);
    const checkedBy = Object.fromEntries(
      run.readiness.not_collected.map((entry) => [
        entry.item,
        entry.checked_by,
      ]),
    );
    assert.match(
      checkedBy["SBOM (CycloneDX and SPDX)"],
      /static security gates/,
    );
    assert.match(
      checkedBy["Container image scan (trivy image)"],
      /container image scan/,
    );
    assert.match(checkedBy["Secret scan (gitleaks)"], /static security gates/);
    assert.match(checkedBy["Contract tests"], /merge gate/);
    assert.ok(checkedBy["Critical path tests (e2e)"]);
  });

  test("a real failure is still NO-GO", () => {
    const run = scorecard({ "reports/junit-contract.xml": junit(3, 1) }, [
      "--lane",
      "pr",
      "--no-fail",
    ]);
    assert.equal(run.readiness.release_decision, "NO-GO");
    assert.deepEqual(run.readiness.blockers, [
      "Contract tests are not passing",
    ]);
    assert.ok(
      !run.readiness.not_collected.some(
        (entry) => entry.item === "Contract tests",
      ),
    );
  });

  test("a secret finding is NO-GO", () => {
    const run = scorecard({ "reports/gitleaks.sarif": sarif(2) }, [
      "--lane",
      "pr",
      "--no-fail",
    ]);
    assert.equal(run.readiness.release_decision, "NO-GO");
    assert.ok(run.readiness.blockers.includes("2 secret finding(s) detected"));
  });

  test("NO-GO in the pr lane fails the process without --no-fail", () => {
    const run = scorecard({ "reports/junit-contract.xml": junit(3, 1) }, [
      "--lane",
      "pr",
    ]);
    assert.equal(run.status, 1);
  });

  test("full evidence is GO in the pr lane too", () => {
    const run = scorecard(fullEvidence(), ["--lane", "pr"]);
    assert.equal(run.readiness.release_decision, "GO");
    assert.deepEqual(run.readiness.not_collected, []);
  });

  test("an unknown lane is rejected", () => {
    const dir = workdir({});
    const result = spawnSync(
      process.execPath,
      [
        "--experimental-strip-types",
        "--no-warnings",
        SCORECARD,
        "--lane",
        "staging",
      ],
      {
        cwd: dir,
        encoding: "utf8",
      },
    );
    assert.equal(result.status, 2);
    assert.match(result.stderr, /--lane must be/);
  });
});

describe("report surfaces", () => {
  test("Markdown leads with the decision and lists blockers, warnings, not collected and metric sources", () => {
    const run = scorecard({}, ["--lane", "pr"]);
    const lines = run.markdown.split("\n");
    assert.equal(lines[0], "## Release readiness: ADVISORY");
    for (const heading of [
      "### Blockers (0)",
      "### Warnings (0)",
      "### Not collected in this lane",
      "### Metrics",
    ]) {
      assert.ok(run.markdown.includes(heading), `missing ${heading}`);
    }
    assert.match(
      run.markdown,
      /\| SBOM generated \| false \| true \| security\/sbom\/securedox-source\.cdx\.json/,
    );
  });

  test("the release lane has no 'not collected' section", () => {
    const run = scorecard({}, ["--no-fail"]);
    assert.ok(run.markdown.startsWith("## Release readiness: NO-GO\n"));
    assert.ok(!run.markdown.includes("Not collected"));
  });

  test("the Markdown is appended to GITHUB_STEP_SUMMARY", () => {
    const summaryDir = mkdtempSync(join(tmpdir(), "summary-"));
    const summary = join(summaryDir, "summary.md");
    writeFileSync(summary, "previous step\n");
    const run = scorecard({}, ["--lane", "pr"], {
      GITHUB_STEP_SUMMARY: summary,
    });
    assert.ok(run.markdown.length > 0);
    assert.equal(
      readFileSync(summary, "utf8"),
      `previous step\n${run.markdown}`,
    );
  });

  test("annotations: notice for ADVISORY, warning for pr NO-GO, error for release NO-GO", () => {
    const env = { GITHUB_ACTIONS: "true" };
    assert.match(
      scorecard({}, ["--lane", "pr"], env).stdout,
      /^::notice title=Release readiness \(pr lane\)::ADVISORY/m,
    );
    assert.match(
      scorecard(
        { "reports/junit-contract.xml": junit(3, 1) },
        ["--lane", "pr", "--no-fail"],
        env,
      ).stdout,
      /^::warning title=Release readiness \(pr lane\)::NO-GO/m,
    );
    assert.match(
      scorecard({}, ["--no-fail"], env).stdout,
      /^::error title=Release readiness \(release lane\)::NO-GO/m,
    );
    assert.match(
      scorecard(fullEvidence(), [], env).stdout,
      /^::notice title=Release readiness \(release lane\)::GO/m,
    );
  });
});

describe("flake rate", () => {
  const flake = (files: Record<string, string>) => {
    const dir = workdir(files);
    const result = spawnSync(
      process.execPath,
      ["--experimental-strip-types", "--no-warnings", FLAKE],
      {
        cwd: dir,
        encoding: "utf8",
      },
    );
    let summary: Record<string, unknown> | null = null;
    try {
      summary = JSON.parse(
        readFileSync(join(dir, "reports/flake-summary.json"), "utf8"),
      );
    } catch {
      summary = null;
    }
    return { status: result.status, summary };
  };

  test("counts Playwright 'flaky' tests over executed tests", () => {
    const run = flake({
      "tests/reports/playwright-results.json": playwright(
        { expected: 3, unexpected: 0, skipped: 2, flaky: 1 },
        1,
      ),
    });
    assert.equal(run.status, 0);
    assert.equal(run.summary?.flake_rate, "25.0%");
    assert.equal(run.summary?.flaky, 1);
    assert.equal(run.summary?.executed, 4);
    assert.equal(run.summary?.retries_enabled, true);
  });

  test("records that retries were off", () => {
    const run = flake({
      "tests/reports/playwright-results.json": playwright(
        { expected: 3, unexpected: 0, skipped: 0, flaky: 0 },
        0,
      ),
    });
    assert.equal(run.summary?.retries_enabled, false);
  });

  test("with no Playwright report, writes nothing and exits 1 instead of reporting 0%", () => {
    const run = flake({});
    assert.equal(run.status, 1);
    assert.equal(run.summary, null);
  });

  test("the scorecard treats a run without retries as missing flake evidence", () => {
    const files = fullEvidence();
    files["reports/flake-summary.json"] = JSON.stringify({
      flake_rate: "0.0%",
      retries_enabled: false,
    });
    const run = scorecard(files);
    assert.equal(run.readiness.quality.flake_rate, "missing");
    assert.ok(
      run.readiness.warnings.includes("Flake-rate evidence is missing"),
    );
  });

  test("a flake rate above the threshold blocks", () => {
    const files = fullEvidence();
    files["reports/flake-summary.json"] = JSON.stringify({
      flake_rate: "33.3%",
      retries_enabled: true,
    });
    const run = scorecard(files, ["--no-fail"]);
    assert.ok(run.readiness.blockers.includes("Flake rate exceeds threshold"));
  });
});

describe("workflow wiring", () => {
  type Step = {
    name?: string;
    run?: string;
    if?: string;
    "continue-on-error"?: boolean;
    env?: Record<string, string>;
  };
  type Job = {
    name?: string;
    permissions?: Record<string, string>;
    steps: Step[];
  };
  const workflow = (file: string) =>
    parse(readFileSync(join(ROOT, ".github/workflows", file), "utf8")) as {
      permissions?: Record<string, string>;
      jobs: Record<string, Job>;
    };

  test("the advisory release job runs the scorecard in the pr lane", () => {
    const steps =
      workflow("release-gates.yml").jobs["advisory-readiness"].steps;
    assert.ok(
      steps.some(
        (step) => step.run === "yarn gate:release --no-fail --lane pr",
      ),
    );
  });

  test("the strict release job stays in the release lane and blocks", () => {
    const steps = workflow("release-gates.yml").jobs["release-readiness"].steps;
    const gate = steps.find(
      (step) => step.name === "Release readiness scorecard",
    );
    assert.equal(gate?.run, "yarn gate:release");
    assert.equal(gate?.["continue-on-error"], undefined);
  });

  test("the strict lane runs e2e with one retry and then check:flake", () => {
    const evidence = workflow("release-gates.yml").jobs[
      "release-readiness"
    ].steps.find((step) => step.name === "Generate quality evidence");
    const lines = (evidence?.run ?? "").split("\n").map((line) => line.trim());
    const e2e = lines.indexOf(
      "run_evidence env PLAYWRIGHT_RETRIES=1 yarn test:e2e",
    );
    const flakeCheck = lines.indexOf("run_evidence yarn check:flake");
    assert.ok(e2e >= 0, "e2e with PLAYWRIGHT_RETRIES=1 not found");
    assert.ok(flakeCheck > e2e, "check:flake must run after e2e");
  });

  test("the merge gate never retries e2e, so a flaky failure still fails there", () => {
    const text = readFileSync(
      join(ROOT, ".github/workflows/merge-gate.yml"),
      "utf8",
    );
    assert.ok(!text.includes("PLAYWRIGHT_RETRIES"));
  });

  test("only the merge gate job may write to pull requests, and its comment steps cannot fail the gate", () => {
    const mergeGate = workflow("merge-gate.yml");
    assert.deepEqual(mergeGate.permissions, { contents: "read" });
    for (const [id, job] of Object.entries(mergeGate.jobs)) {
      if (id === "gate") {
        assert.deepEqual(job.permissions, {
          contents: "read",
          "pull-requests": "write",
        });
      } else {
        assert.equal(
          job.permissions,
          undefined,
          `job ${id} must not widen permissions`,
        );
      }
    }
    const steps = mergeGate.jobs.gate.steps;
    const scorecardStep = steps.find((step) =>
      step.run?.includes("gate:release"),
    );
    const comment = steps.find(
      (step) => step.run === "./scripts/gates/post-pr-summary.sh",
    );
    assert.ok(scorecardStep, "no gate:release step in the gate job");
    assert.ok(comment, "no post-pr-summary.sh step in the gate job");
    assert.equal(scorecardStep["continue-on-error"], true);
    assert.equal(comment["continue-on-error"], true);
    assert.match(scorecardStep.run ?? "", /--lane pr/);
    assert.match(scorecardStep.run ?? "", /--no-fail/);
    // The comment comes after every fail-closed step, so it can report them.
    const lastFailClosed = Math.max(
      ...steps.map((step, index) =>
        step.name?.startsWith("Fail closed") ? index : -1,
      ),
    );
    assert.ok(steps.indexOf(comment) > lastFailClosed);
  });
});
