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
  not_collected: Array<{
    item: string;
    checked_by: string;
    reason: "elsewhere" | "not_needed";
  }>;
  security: { secrets_found: number | null };
  metrics: Array<{
    metric: string;
    value: string;
    status: string;
    level: string;
    note: string;
  }>;
};

const row = (readiness: Readiness, metric: string) => {
  const found = readiness.metrics.find((item) => item.metric === metric);
  assert.ok(found, `no metrics row "${metric}"`);
  return found;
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

  test("a Semgrep error is NO-GO: its level is on the rule, not the finding", () => {
    const semgrep = JSON.stringify({
      runs: [
        {
          tool: {
            driver: {
              rules: [{ id: "r", defaultConfiguration: { level: "error" } }],
            },
          },
          results: [{ ruleId: "r" }],
        },
      ],
    });
    const run = scorecard({ "reports/semgrep.sarif": semgrep }, [
      "--lane",
      "pr",
      "--no-fail",
    ]);
    assert.equal(run.readiness.release_decision, "NO-GO");
    assert.ok(
      run.readiness.blockers.includes("1 SAST blocker(s) detected"),
      run.readiness.blockers.join("\n"),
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
    assert.equal(lines[0], "## 🟡 Release readiness: ADVISORY");
    for (const heading of [
      "Legend: 🟢 passed",
      "### Blockers (0)",
      "### Warnings (0)",
      "### 🟡 Not collected in this lane",
      "### Metrics",
      "| Status | Metric | Value | Required | Source | Note |",
    ]) {
      assert.ok(run.markdown.includes(heading), `missing ${heading}`);
    }
    assert.match(
      run.markdown,
      /\| 🟡 not collected here \| SBOM generated \| not collected \| CycloneDX and SPDX \| security\/sbom\/securedox-source\.cdx\.json, security\/sbom\/securedox-source\.spdx\.json \| checked by static security gates/,
    );
  });

  test("the release lane has no 'not collected' section", () => {
    const run = scorecard({}, ["--no-fail"]);
    assert.ok(run.markdown.startsWith("## 🔴 Release readiness: NO-GO\n"));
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

describe("metric statuses", () => {
  const plan = (reports: string[]): Record<string, string> => ({
    "reports/merge-gate-plan.json": JSON.stringify({ reports }),
  });

  test("an absent scan report reads 'not collected', never 0 (the PR #15 report showed 0)", () => {
    const run = scorecard({}, ["--lane", "pr"]);
    assert.equal(run.readiness.security.secrets_found, null);
    const secrets = row(run.readiness, "Secrets found");
    assert.equal(secrets.value, "not collected");
    assert.equal(secrets.status, "not_collected");
    assert.match(secrets.note, /static security gates/);
    assert.match(
      run.markdown,
      /\| 🟡 not collected here \| Secrets found \| not collected \|/,
    );
  });

  test("a present, clean scan report reads 0 and passed", () => {
    const run = scorecard({ "reports/gitleaks.sarif": sarif(0) }, [
      "--lane",
      "pr",
    ]);
    assert.equal(run.readiness.security.secrets_found, 0);
    const secrets = row(run.readiness, "Secrets found");
    assert.equal(secrets.value, "0");
    assert.equal(secrets.status, "passed");
  });

  test("an unreadable scan report blocks in both lanes instead of reading as clean", () => {
    for (const lane of [[], ["--lane", "pr"]]) {
      const run = scorecard({ "reports/gitleaks.sarif": "{not json" }, [
        ...lane,
        "--no-fail",
      ]);
      assert.equal(run.readiness.release_decision, "NO-GO");
      assert.ok(
        run.readiness.blockers.includes(
          "Secret scan report reports/gitleaks.sarif is unreadable",
        ),
        JSON.stringify(run.readiness.blockers),
      );
      assert.equal(row(run.readiness, "Secrets found").status, "failed");
    }
  });

  test("pr lane with a plan: a report this change needs but did not get blocks, and is red", () => {
    const run = scorecard(plan(["reports/junit-contract.xml"]), [
      "--lane",
      "pr",
      "--no-fail",
    ]);
    assert.equal(run.readiness.release_decision, "NO-GO");
    assert.ok(
      run.readiness.blockers.includes(
        "Contract tests: evidence is missing, and this change needs it",
      ),
      JSON.stringify(run.readiness.blockers),
    );
    const contract = row(run.readiness, "Contract tests");
    assert.equal(contract.status, "missing");
    assert.match(run.markdown, /\| 🔴 missing \| Contract tests \|/);
  });

  test("pr lane with a plan: a report no touched area reads is 'not needed', not missing", () => {
    const files = { ...fullEvidence(), ...plan(["reports/junit-api.xml"]) };
    delete files["reports/junit-contract.xml"];
    delete files["reports/performance-summary.json"];
    const run = scorecard(files, ["--lane", "pr"]);
    assert.equal(run.readiness.release_decision, "ADVISORY");
    assert.deepEqual(run.readiness.blockers, []);
    assert.equal(row(run.readiness, "Contract tests").status, "not_needed");
    assert.equal(
      row(run.readiness, "p95 upload latency (ms)").status,
      "not_needed",
    );
    const notNeeded = run.readiness.not_collected.filter(
      (entry) => entry.reason === "not_needed",
    );
    assert.deepEqual(notNeeded.map((entry) => entry.item).sort(), [
      "Contract tests",
      "Performance (k6)",
    ]);
    assert.match(run.markdown, /### ⚪ Not needed for this change \(2\)/);
    assert.match(
      run.markdown,
      /\| ⚪ not needed \| Contract tests \| not needed \|/,
    );
  });

  test("pr lane with a plan: a needed warning-level report that is missing warns, and is orange", () => {
    const files = {
      ...fullEvidence(),
      ...plan(["reports/performance-summary.json"]),
    };
    delete files["reports/performance-summary.json"];
    const run = scorecard(files, ["--lane", "pr"]);
    assert.ok(
      run.readiness.warnings.includes(
        "Performance (k6): evidence is missing, and this change needs it",
      ),
      JSON.stringify(run.readiness.warnings),
    );
    assert.match(run.markdown, /\| 🟠 missing \| p95 upload latency \(ms\) \|/);
  });

  test("pr lane with a plan: a critical suite the change does not need leaves the rate green, with a note", () => {
    const files = {
      ...fullEvidence(),
      ...plan(["reports/junit-api.xml", "reports/junit-ocr.xml"]),
    };
    delete files["tests/reports/playwright-results.json"];
    const run = scorecard(files, ["--lane", "pr"]);
    const rate = row(run.readiness, "Critical path pass rate");
    assert.equal(rate.status, "passed");
    assert.equal(rate.value, "100% of executed");
    assert.match(rate.note, /e2e \(not needed\)/);
    assert.deepEqual(run.readiness.blockers, []);
  });

  test("release lane: every row of an empty checkout is red or orange, none green", () => {
    const run = scorecard({}, ["--no-fail"]);
    for (const item of run.readiness.metrics) {
      if (
        item.level === "info" ||
        item.metric === "Unapproved AI-generated tests"
      )
        continue;
      assert.ok(
        ["missing", "failed"].includes(item.status),
        `${item.metric}: ${item.status}`,
      );
    }
  });

  test("release lane: full evidence is all green, and a missing DB smoke report now warns", () => {
    const run = scorecard(fullEvidence());
    for (const item of run.readiness.metrics) {
      if (item.level === "info") continue;
      assert.equal(item.status, "passed", item.metric);
    }
    const files = fullEvidence();
    delete files["reports/junit-db.xml"];
    const noDb = scorecard(files);
    assert.equal(noDb.readiness.release_decision, "GO");
    assert.ok(noDb.readiness.warnings.includes("DB smoke evidence is missing"));
    assert.match(noDb.markdown, /\| 🟠 missing \| DB smoke \|/);
  });

  test("unit coverage is shown when the merge gate unit job left it", () => {
    const run = scorecard(
      {
        "reports/coverage-unit.xml":
          '<?xml version="1.0" ?><coverage version="7" line-rate="0.873" branch-rate="0"></coverage>',
      },
      ["--lane", "pr"],
    );
    const coverage = row(run.readiness, "Unit line coverage");
    assert.equal(coverage.value, "87.3%");
    assert.equal(coverage.status, "info");
  });
});

describe("report timestamps", () => {
  const generated = (env: Record<string, string>) =>
    scorecard({}, ["--lane", "pr"], env).markdown.match(
      /^Generated (.*)\.$/m,
    )?.[1] ?? "";
  const clock = String.raw`[A-Z][a-z]{2} \d{1,2}, \d{4}, \d{1,2}:\d{2}:\d{2}\s(?:AM|PM)`;

  test("REPORT_TIMEZONE gives a 12-hour local time with UTC alongside", () => {
    assert.match(
      generated({ REPORT_TIMEZONE: "America/New_York" }),
      new RegExp(`^${clock} (?:EST|EDT) \\(${clock} UTC\\)$`),
    );
  });

  test("unset REPORT_TIMEZONE gives UTC only", () => {
    assert.match(
      generated({ REPORT_TIMEZONE: "" }),
      new RegExp(`^${clock} UTC$`),
    );
  });

  test("an invalid REPORT_TIMEZONE falls back to UTC and says so", () => {
    assert.match(
      generated({ REPORT_TIMEZONE: "Mars/Olympus" }),
      new RegExp(
        `^${clock} UTC \\(REPORT_TIMEZONE "Mars/Olympus" is not a valid timezone\\)$`,
      ),
    );
  });

  test("the JSON keeps the ISO UTC timestamp", () => {
    const run = scorecard({}, ["--lane", "pr"], {
      REPORT_TIMEZONE: "America/New_York",
    });
    const iso = (run.readiness as unknown as { generated_at: string })
      .generated_at;
    assert.match(iso, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/);
  });

  test("both report workflows set REPORT_TIMEZONE from the repository variable", () => {
    for (const file of ["merge-gate.yml", "release-gates.yml"]) {
      const parsed = parse(
        readFileSync(join(ROOT, ".github/workflows", file), "utf8"),
      ) as {
        env?: Record<string, string>;
      };
      assert.equal(
        parsed.env?.REPORT_TIMEZONE,
        "${{ vars.REPORT_TIMEZONE || 'America/New_York' }}",
        file,
      );
    }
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

  test("the secret scan sees every commit, and the scanners are tested before they scan", () => {
    const { steps } = workflow("security-gates.yml").jobs["static-security"];
    const checkout = steps[0] as { uses?: string; with?: object };
    assert.match(checkout.uses ?? "", /^actions\/checkout@/);
    assert.deepEqual(checkout.with, { "fetch-depth": 0 });
    const at = (run: string) => steps.findIndex((step) => step.run === run);
    assert.ok(at("yarn test:scanners") > 0);
    assert.ok(at("yarn test:scanners") < at("make secrets"));
    assert.ok(!steps[at("yarn test:scanners")]["continue-on-error"]);
  });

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
