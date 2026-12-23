import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import { dirname } from "node:path";
import { loadReleaseThresholds } from "./gates/lib/tier-policy.ts";

// Two lanes read the same evidence and apply the same failure rules:
//
//   release (default)  main and manual dispatch. Missing evidence is a
//                      blocker, exactly as before; the decision is GO or NO-GO.
//   pr                 pull requests. This lane cannot collect some evidence
//                      (no image scan, no SBOM, often no stack). Missing
//                      evidence is listed as "not collected here" together
//                      with the required check that does collect it. A real
//                      failure still blocks. With no failures the decision is
//                      ADVISORY, never GO, because the evidence is partial.
type ReleaseLane = "release" | "pr";
type ReleaseDecision = "GO" | "NO-GO" | "ADVISORY";

type NotCollected = { item: string; checked_by: string };

type ReleaseReadiness = {
  release_decision: ReleaseDecision;
  lane: ReleaseLane;
  generated_at: string;
  thresholds: {
    max_flake_rate: string;
    max_p95_latency_ms: number;
    max_error_rate: string;
    min_critical_path_pass_rate: string;
    max_ocr_p95_latency_ms: number;
  };
  quality: {
    critical_path_pass_rate: string;
    flake_rate: string;
    contract_tests: "passed" | "failed" | "missing";
    critical_path_tests: "passed" | "failed" | "missing";
    critical_path_missing_suites: string[];
    total_tests: number;
    failed_tests: number;
    skipped_tests: number;
  };
  security: {
    secrets_found: number;
    sast_blockers: number;
    critical_dependency_vulns: number;
    critical_container_vulns: number;
    sbom_generated: boolean;
    idor_tests: "passed" | "failed" | "missing";
    sensitive_log_leakage: "not_detected" | "detected" | "missing";
  };
  reliability: {
    p95_upload_latency_ms: number | null;
    error_rate: string;
    audit_log_validation: "passed" | "failed" | "missing";
    ocr_p95_latency_ms: number | null;
    ocr_quality: "passed" | "failed" | "missing";
  };
  data_integrity: {
    db_smoke: "passed" | "failed" | "missing";
    audit_sequence: "passed" | "failed" | "missing";
  };
  ai_generated_tests: {
    unapproved_tests: number;
    status: "passed" | "failed";
  };
  blockers: string[];
  warnings: string[];
  not_collected: NotCollected[];
  evidence: Record<string, string>;
};

type TestSummary = {
  status: "passed" | "failed" | "missing";
  total: number;
  failed: number;
  skipped: number;
};

const outputPath = argValue("--output") ?? "reports/release-readiness.json";
const prometheusOutputPath =
  argValue("--prometheus-output") ?? "reports/release-readiness.prom";
const noFail = process.argv.includes("--no-fail");
const markdownOutputPath =
  argValue("--markdown-output") ?? outputPath.replace(/\.json$/, ".md");
const laneArg = argValue("--lane") ?? "release";
if (laneArg !== "release" && laneArg !== "pr") {
  console.error(`--lane must be "release" or "pr", got "${laneArg}"`);
  process.exit(2);
}
const lane: ReleaseLane = laneArg === "pr" ? "pr" : "release";

// The required check that collects each kind of evidence. The pr lane names
// it next to anything it could not collect, so a reader knows where to look.
const CHECKED_BY = {
  stack:
    "merge gate (when an area that reads it applies) and the release lane on main",
  secrets: "static security gates",
  sast: "static security gates",
  dependencies: "static security gates",
  sbom: "static security gates and release security policy",
  images: "container image scan",
} as const;

// Precedence: GATE_* environment override, then release_thresholds in
// security/policies/risk-model.yml, then the historical built-in default.
const policy = loadReleaseThresholds() ?? {};
const thresholds = {
  maxFlakeRate: envNumber(
    "GATE_MAX_FLAKE_RATE",
    policy.max_flake_rate_percent ?? 2.0,
  ),
  maxP95LatencyMs: envNumber(
    "GATE_MAX_P95_MS",
    policy.max_p95_upload_latency_ms ?? 800,
  ),
  maxOcrP95LatencyMs: envNumber(
    "GATE_MAX_OCR_P95_MS",
    policy.max_p95_ocr_latency_ms ?? 5_000,
  ),
  maxErrorRate: envNumber(
    "GATE_MAX_ERROR_RATE",
    policy.max_error_rate_percent ?? 1.0,
  ),
  minCriticalPathPassRate: envNumber(
    "GATE_MIN_CRITICAL_PATH_PASS_RATE",
    policy.critical_path_pass_rate_percent ?? 100,
  ),
  secretsAllowed: policy.secrets_allowed ?? 0,
  maxCriticalDependencyVulns: policy.max_critical_dependency_vulns ?? 0,
  maxCriticalContainerVulns: policy.max_critical_container_vulns ?? 0,
};

const evidence = {
  junitApi: "reports/junit-api.xml",
  junitDb: "reports/junit-db.xml",
  junitSecurity: "reports/junit-security.xml",
  junitOcr: "reports/junit-ocr.xml",
  junitContract: "reports/junit-contract.xml",
  playwrightE2e: "tests/reports/playwright-results.json",
  playwrightSecurity: "tests/reports/security-playwright-results.json",
  gitleaks: "reports/gitleaks.sarif",
  semgrep: "reports/semgrep.sarif",
  trivyFs: "reports/trivy-fs.json",
  trivyImages: "reports/trivy-images.json",
  sbomCycloneDx: "security/sbom/securedox-source.cdx.json",
  sbomSpdx: "security/sbom/securedox-source.spdx.json",
  performance: "reports/performance-summary.json",
  ocrQuality: "tests/reports/ocr-quality-summary.json",
  flake: "reports/flake-summary.json",
  audit: "tests/reports/api-smoke.json",
};

const api = readJUnit(evidence.junitApi);
const db = readJUnit(evidence.junitDb);
const securityPy = readJUnit(evidence.junitSecurity);
const ocr = readJUnit(evidence.junitOcr);
const contract = readJUnit(evidence.junitContract);
const e2e = readPlaywright(evidence.playwrightE2e);
const securityTs = readPlaywright(evidence.playwrightSecurity);

// The pass rate counts executed tests only. A skipped test proves nothing,
// so it neither passes nor fails; before, skips counted as passes and a run
// with every API test skipped read "100%".
const criticalSuites = { api, e2e, ocr };
const criticalMissingSuites = Object.entries(criticalSuites)
  .filter(([, summary]) => summary.status === "missing")
  .map(([name]) => name);
const criticalTotals = sumTests(api, e2e, ocr);
const criticalExecuted = criticalTotals.total - criticalTotals.skipped;
const criticalPassRate =
  criticalExecuted === 0
    ? null
    : ((criticalExecuted - criticalTotals.failed) / criticalExecuted) * 100;

const flakeRate = readFlakeRate(evidence.flake);
const performance = readPerformance(evidence.performance);
const ocrQuality = readOcrQuality(evidence.ocrQuality);
const secretsFound = countSarifResults(evidence.gitleaks);
const sastBlockers = countSarifResults(evidence.semgrep, ["error"]);
const dependencyCriticals = countTrivyCriticals(evidence.trivyFs);
const containerCriticals = countTrivyCriticals(evidence.trivyImages);
const sbomGenerated =
  existsAndNonEmpty(evidence.sbomCycloneDx) &&
  existsAndNonEmpty(evidence.sbomSpdx);
const unapprovedGeneratedTests = countUnapprovedGeneratedTests();
const idorStatus = specStatus(
  evidence.playwrightSecurity,
  "authorization-idor",
);
const logRedactionStatus = specStatus(
  evidence.playwrightSecurity,
  "log-redaction",
);
const uploadValidationStatus = specStatus(
  evidence.playwrightSecurity,
  "upload-validation",
);
const auditReport = readJson<{ audit_actions?: string[] }>(evidence.audit);
const auditSequenceStatus = auditReport
  ? auditReport.audit_actions?.includes("DOCUMENT_UPLOADED") &&
    auditReport.audit_actions?.includes("DOCUMENT_SUBMITTED")
    ? "passed"
    : "failed"
  : api.status === "missing"
    ? "missing"
    : "passed";

const blockers: string[] = [];
const warnings: string[] = [];
const notCollected: NotCollected[] = [];

// Each check is split in two: a failure (blockOn) blocks in both lanes;
// missing evidence (requireEvidence) blocks in the release lane and is listed
// as not collected in the pr lane. The release-lane messages are unchanged.
blockOn(
  api.status === "failed" || e2e.status === "failed",
  "Critical path test failed",
);
if (criticalPassRate === null || criticalMissingSuites.length > 0) {
  if (lane === "release") {
    blockOn(true, "Critical path test evidence is missing");
  } else {
    const suites =
      criticalMissingSuites.length > 0
        ? criticalMissingSuites
        : ["api", "e2e", "ocr"];
    for (const suite of suites) {
      notCollected.push({
        item: `Critical path tests (${suite})`,
        checked_by: CHECKED_BY.stack,
      });
    }
  }
}
blockOn(
  criticalPassRate !== null &&
    criticalPassRate < thresholds.minCriticalPathPassRate,
  `Critical path pass rate is below ${thresholds.minCriticalPathPassRate}%`,
);
blockOn(contract.status === "failed", "Contract tests are not passing");
requireEvidence(
  contract.status === "missing",
  "Contract tests are not passing",
  "Contract tests",
  CHECKED_BY.stack,
);
blockOn(ocr.status === "failed", "OCR validation tests are not passing");
requireEvidence(
  ocr.status === "missing",
  "OCR validation tests are not passing",
  "OCR validation tests",
  CHECKED_BY.stack,
);
blockOn(idorStatus === "failed", "IDOR/security access test is not passing");
requireEvidence(
  idorStatus === "missing",
  "IDOR/security access test is not passing",
  "IDOR/security access test",
  CHECKED_BY.stack,
);
blockOn(
  uploadValidationStatus === "failed",
  "Upload validation security test is not passing",
);
requireEvidence(
  uploadValidationStatus === "missing",
  "Upload validation security test is not passing",
  "Upload validation security test",
  CHECKED_BY.stack,
);
blockOn(logRedactionStatus === "failed", "Sensitive log leakage is detected");
requireEvidence(
  logRedactionStatus === "missing",
  "Sensitive log redaction evidence is missing",
  "Sensitive log redaction test",
  CHECKED_BY.stack,
);
requireEvidence(
  !existsAndNonEmpty(evidence.gitleaks),
  "Secret scan evidence is missing",
  "Secret scan (gitleaks)",
  CHECKED_BY.secrets,
);
requireEvidence(
  !existsAndNonEmpty(evidence.semgrep),
  "SAST evidence is missing",
  "SAST (semgrep)",
  CHECKED_BY.sast,
);
requireEvidence(
  !existsAndNonEmpty(evidence.trivyFs),
  "Dependency/container filesystem scan evidence is missing",
  "Dependency scan (trivy fs)",
  CHECKED_BY.dependencies,
);
requireEvidence(
  !existsAndNonEmpty(evidence.trivyImages),
  "Container image scan evidence is missing",
  "Container image scan (trivy image)",
  CHECKED_BY.images,
);
blockOn(
  secretsFound > thresholds.secretsAllowed,
  `${secretsFound} secret finding(s) detected`,
);
blockOn(sastBlockers > 0, `${sastBlockers} SAST blocker(s) detected`);
blockOn(
  dependencyCriticals > thresholds.maxCriticalDependencyVulns,
  `${dependencyCriticals} critical dependency vulnerability finding(s)`,
);
blockOn(
  containerCriticals > thresholds.maxCriticalContainerVulns,
  `${containerCriticals} critical container vulnerability finding(s)`,
);
requireEvidence(
  !sbomGenerated,
  "SBOM is missing",
  "SBOM (CycloneDX and SPDX)",
  CHECKED_BY.sbom,
);
if (
  performance.p95UploadLatencyMs !== null &&
  performance.p95UploadLatencyMs > thresholds.maxP95LatencyMs
) {
  blockOn(
    true,
    `p95 upload latency ${performance.p95UploadLatencyMs}ms exceeds ${thresholds.maxP95LatencyMs}ms`,
  );
}
if (
  performance.errorRatePercent !== null &&
  performance.errorRatePercent > thresholds.maxErrorRate
) {
  blockOn(
    true,
    `Error rate ${formatPercent(performance.errorRatePercent)} exceeds ${formatPercent(thresholds.maxErrorRate)}`,
  );
}
blockOn(
  flakeRate !== null && flakeRate > thresholds.maxFlakeRate,
  "Flake rate exceeds threshold",
);
blockOn(
  ocrQuality.p95OcrLatencyMs !== null &&
    ocrQuality.p95OcrLatencyMs > thresholds.maxOcrP95LatencyMs,
  `OCR p95 latency ${ocrQuality.p95OcrLatencyMs}ms exceeds ${thresholds.maxOcrP95LatencyMs}ms`,
);
blockOn(ocrQuality.status === "failed", "OCR quality validation failed");
blockOn(db.status === "failed", "DB/data integrity smoke test failed");
// Every security suite blocks on a failure, not only the specs named above:
// an auth, error-handling or header regression is a release blocker too.
blockOn(securityPy.status === "failed", "Python security tests are failing");
blockOn(
  securityTs.status === "failed",
  "Playwright security suite has failing tests",
);
blockOn(
  auditSequenceStatus === "failed",
  "Audit log validation failed or is missing",
);
requireEvidence(
  auditSequenceStatus === "missing",
  "Audit log validation failed or is missing",
  "Audit log sequence",
  CHECKED_BY.stack,
);
blockOn(
  unapprovedGeneratedTests > 0,
  `${unapprovedGeneratedTests} AI-generated test(s) lack review approval`,
);

warnOnMissing(
  securityPy.status === "missing",
  "Python security smoke evidence is missing",
  "Python security tests",
  CHECKED_BY.stack,
);
warnOnMissing(
  securityTs.status === "missing",
  "Playwright security evidence is missing",
  "Playwright security suite",
  CHECKED_BY.stack,
);
warnOnMissing(
  performance.p95UploadLatencyMs === null,
  "Performance evidence is missing",
  "Performance (k6)",
  CHECKED_BY.stack,
);
warnOnMissing(
  ocrQuality.status === "missing",
  "OCR quality evidence is missing",
  "OCR quality summary",
  CHECKED_BY.stack,
);
warnOnMissing(
  flakeRate === null,
  "Flake-rate evidence is missing",
  "Flake rate (e2e retries)",
  "the release lane on main",
);

const decision: ReleaseDecision =
  blockers.length > 0
    ? "NO-GO"
    : lane === "pr" && notCollected.length > 0
      ? "ADVISORY"
      : "GO";

const readiness: ReleaseReadiness = {
  release_decision: decision,
  lane,
  generated_at: new Date().toISOString(),
  thresholds: {
    max_flake_rate: formatPercent(thresholds.maxFlakeRate),
    max_p95_latency_ms: thresholds.maxP95LatencyMs,
    max_error_rate: formatPercent(thresholds.maxErrorRate),
    min_critical_path_pass_rate: formatPercent(
      thresholds.minCriticalPathPassRate,
    ),
    max_ocr_p95_latency_ms: thresholds.maxOcrP95LatencyMs,
  },
  quality: {
    critical_path_pass_rate:
      criticalPassRate === null ? "missing" : formatPercent(criticalPassRate),
    flake_rate: flakeRate === null ? "missing" : formatPercent(flakeRate),
    contract_tests: contract.status,
    critical_path_tests: summarizeStatus(api, e2e, ocr),
    critical_path_missing_suites: criticalMissingSuites,
    total_tests: criticalTotals.total,
    failed_tests: criticalTotals.failed,
    skipped_tests: criticalTotals.skipped,
  },
  security: {
    secrets_found: secretsFound,
    sast_blockers: sastBlockers,
    critical_dependency_vulns: dependencyCriticals,
    critical_container_vulns: containerCriticals,
    sbom_generated: sbomGenerated,
    idor_tests: idorStatus,
    sensitive_log_leakage:
      logRedactionStatus === "passed"
        ? "not_detected"
        : logRedactionStatus === "failed"
          ? "detected"
          : "missing",
  },
  reliability: {
    p95_upload_latency_ms: performance.p95UploadLatencyMs,
    error_rate:
      performance.errorRatePercent === null
        ? "missing"
        : formatPercent(performance.errorRatePercent),
    audit_log_validation: auditSequenceStatus,
    ocr_p95_latency_ms: ocrQuality.p95OcrLatencyMs,
    ocr_quality: ocrQuality.status,
  },
  data_integrity: {
    db_smoke: db.status,
    audit_sequence: auditSequenceStatus,
  },
  ai_generated_tests: {
    unapproved_tests: unapprovedGeneratedTests,
    status: unapprovedGeneratedTests === 0 ? "passed" : "failed",
  },
  blockers,
  warnings,
  not_collected: notCollected,
  evidence,
};

mkdirSync(dirname(outputPath), { recursive: true });
writeFileSync(outputPath, `${JSON.stringify(readiness, null, 2)}\n`);
writePrometheusEvidence(prometheusOutputPath, readiness, {
  criticalPassRate,
  flakeRate,
  blockerGates: blockers.map(classifyBlocker),
});
const markdown = renderMarkdown(readiness);
mkdirSync(dirname(markdownOutputPath), { recursive: true });
writeFileSync(markdownOutputPath, markdown);
if (process.env.GITHUB_STEP_SUMMARY) {
  appendFileSync(process.env.GITHUB_STEP_SUMMARY, markdown);
}
if (process.env.GITHUB_ACTIONS === "true") {
  console.log(annotation(readiness));
}
console.log(JSON.stringify(readiness, null, 2));

if (readiness.release_decision === "NO-GO" && !noFail) {
  process.exit(1);
}

function readJUnit(path: string): TestSummary {
  if (!existsAndNonEmpty(path)) {
    return { status: "missing", total: 0, failed: 0, skipped: 0 };
  }
  const xml = readFileSync(path, "utf8");
  const tests = numberAttr(xml, "tests");
  const failures = numberAttr(xml, "failures");
  const errors = numberAttr(xml, "errors");
  const skipped = numberAttr(xml, "skipped");
  const failed = failures + errors;
  // A suite where every test skipped (for example, the API suite without a
  // running stack) executed nothing, so it counts as missing evidence.
  if (failed === 0 && tests - skipped <= 0) {
    return { status: "missing", total: tests, failed: 0, skipped };
  }
  return {
    status: failed > 0 ? "failed" : "passed",
    total: tests,
    failed,
    skipped,
  };
}

function readPlaywright(path: string): TestSummary {
  const report = readJson<{
    stats?: {
      expected?: number;
      unexpected?: number;
      skipped?: number;
      flaky?: number;
    };
  }>(path);
  if (!report?.stats) {
    return { status: "missing", total: 0, failed: 0, skipped: 0 };
  }
  // "flaky" tests failed first and passed on a retry; they count as passed
  // here and as flakes in reports/flake-summary.json.
  const passed = (report.stats.expected ?? 0) + (report.stats.flaky ?? 0);
  const failed = report.stats.unexpected ?? 0;
  const skipped = report.stats.skipped ?? 0;
  if (failed === 0 && passed === 0) {
    return { status: "missing", total: skipped, failed: 0, skipped };
  }
  return {
    status: failed > 0 ? "failed" : "passed",
    total: passed + failed + skipped,
    failed,
    skipped,
  };
}

function specStatus(
  path: string,
  specNamePart: string,
): "passed" | "failed" | "missing" {
  type PlaywrightSpec = {
    title?: string;
    ok?: boolean;
    tests?: Array<{ results?: Array<{ status?: string }> }>;
  };
  type PlaywrightSuite = {
    title?: string;
    ok?: boolean;
    specs?: PlaywrightSpec[];
    suites?: PlaywrightSuite[];
  };

  const report = readJson<{ suites?: PlaywrightSuite[] }>(path);
  if (!report) {
    return "missing";
  }

  const matched: PlaywrightSpec[] = [];
  const visitSuite = (suite: PlaywrightSuite): void => {
    for (const spec of suite.specs ?? []) {
      if (
        spec.title?.includes(specNamePart) ||
        suite.title?.includes(specNamePart)
      ) {
        matched.push(spec);
      }
    }
    for (const child of suite.suites ?? []) {
      visitSuite(child);
    }
  };
  for (const suite of report.suites ?? []) {
    visitSuite(suite);
  }

  if (matched.length === 0) {
    return "missing";
  }
  return matched.some(
    (spec) =>
      spec.ok === false ||
      spec.tests?.some((test) =>
        test.results?.some(
          (result) => result.status !== "passed" && result.status !== "skipped",
        ),
      ),
  )
    ? "failed"
    : "passed";
}

function readPerformance(path: string): {
  p95UploadLatencyMs: number | null;
  errorRatePercent: number | null;
} {
  const report = readJson<{
    p95_upload_latency_ms?: number;
    p95UploadLatencyMs?: number;
    error_rate?: string | number;
    errorRatePercent?: number;
  }>(path);
  if (!report) {
    return { p95UploadLatencyMs: null, errorRatePercent: null };
  }
  return {
    p95UploadLatencyMs:
      report.p95_upload_latency_ms ?? report.p95UploadLatencyMs ?? null,
    errorRatePercent: parsePercent(
      report.error_rate ?? report.errorRatePercent,
    ),
  };
}

function readFlakeRate(path: string): number | null {
  const report = readJson<{
    flake_rate?: string | number;
    flakeRatePercent?: number;
    retries_enabled?: boolean;
  }>(path);
  // A run without retries cannot observe a flaky test, so its 0% is not
  // evidence; treat it as missing.
  if (!report || report.retries_enabled === false) {
    return null;
  }
  return parsePercent(report.flake_rate ?? report.flakeRatePercent);
}

function readOcrQuality(path: string): {
  p95OcrLatencyMs: number | null;
  status: "passed" | "failed" | "missing";
} {
  const report = readJson<{ p95_ocr_latency_ms?: number; status?: string }>(
    path,
  );
  if (!report) {
    return { p95OcrLatencyMs: null, status: "missing" };
  }
  return {
    p95OcrLatencyMs: report.p95_ocr_latency_ms ?? null,
    status: report.status === "passed" ? "passed" : "failed",
  };
}

function countSarifResults(path: string, levels?: string[]): number {
  const sarif = readJson<{
    runs?: Array<{ results?: Array<{ level?: string }> }>;
  }>(path);
  if (!sarif) {
    return 0;
  }
  return (
    sarif.runs
      ?.flatMap((run) => run.results ?? [])
      .filter((result) =>
        levels ? levels.includes((result.level ?? "").toLowerCase()) : true,
      ).length ?? 0
  );
}

function countTrivyCriticals(path: string): number {
  const report = readJson<{
    Results?: Array<{ Vulnerabilities?: Array<{ Severity?: string }> }>;
  }>(path);
  if (!report) {
    return 0;
  }
  return (
    report.Results?.flatMap((result) => result.Vulnerabilities ?? []).filter(
      (finding) => finding.Severity === "CRITICAL",
    ).length ?? 0
  );
}

function countUnapprovedGeneratedTests(): number {
  const manifest = readJson<{ tests?: Array<{ approved?: boolean }> }>(
    "tests/reports/generated-test-review.json",
  );
  if (!manifest) {
    return 0;
  }
  return manifest.tests?.filter((test) => !test.approved).length ?? 0;
}

function readJson<T>(path: string): T | null {
  if (!existsAndNonEmpty(path)) {
    return null;
  }
  try {
    return JSON.parse(readFileSync(path, "utf8")) as T;
  } catch {
    return null;
  }
}

function existsAndNonEmpty(path: string): boolean {
  return existsSync(path) && readFileSync(path, "utf8").trim().length > 0;
}

function numberAttr(xml: string, attr: string): number {
  const match = xml.match(new RegExp(`${attr}="(\\d+)"`));
  return match ? Number(match[1]) : 0;
}

function sumTests(...summaries: TestSummary[]): {
  total: number;
  failed: number;
  skipped: number;
} {
  return {
    total: summaries.reduce((total, summary) => total + summary.total, 0),
    failed: summaries.reduce((total, summary) => total + summary.failed, 0),
    skipped: summaries.reduce((total, summary) => total + summary.skipped, 0),
  };
}

function summarizeStatus(
  ...summaries: TestSummary[]
): "passed" | "failed" | "missing" {
  if (summaries.some((summary) => summary.status === "failed")) {
    return "failed";
  }
  if (summaries.some((summary) => summary.status === "missing")) {
    return "missing";
  }
  return "passed";
}

function parsePercent(value: string | number | undefined): number | null {
  if (value === undefined) {
    return null;
  }
  if (typeof value === "number") {
    return value;
  }
  const parsed = Number(value.replace("%", ""));
  return Number.isFinite(parsed) ? parsed : null;
}

function formatPercent(value: number): string {
  return `${Number.isInteger(value) ? value : value.toFixed(1)}%`;
}

function envNumber(name: string, fallback: number): number {
  const raw = process.env[name];
  if (!raw) {
    return fallback;
  }
  const parsed = Number(raw);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function argValue(name: string): string | null {
  const index = process.argv.indexOf(name);
  return index >= 0 ? (process.argv[index + 1] ?? null) : null;
}

function blockOn(condition: boolean, message: string): void {
  if (condition) {
    blockers.push(message);
  }
}

// Missing evidence that blocks a release: a blocker in the release lane,
// "not collected here" in the pr lane.
function requireEvidence(
  missing: boolean,
  blocker: string,
  item: string,
  checkedBy: string,
): void {
  if (!missing) {
    return;
  }
  if (lane === "release") {
    blockers.push(blocker);
  } else {
    notCollected.push({ item, checked_by: checkedBy });
  }
}

// Missing evidence that only warns: a warning in the release lane,
// "not collected here" in the pr lane.
function warnOnMissing(
  missing: boolean,
  warning: string,
  item: string,
  checkedBy: string,
): void {
  if (!missing) {
    return;
  }
  if (lane === "release") {
    warnings.push(warning);
  } else {
    notCollected.push({ item, checked_by: checkedBy });
  }
}

function annotation(readiness: ReleaseReadiness): string {
  const counts = `${readiness.blockers.length} blocker(s), ${readiness.warnings.length} warning(s), ${readiness.not_collected.length} not collected`;
  const title = `title=Release readiness (${readiness.lane} lane)`;
  if (readiness.release_decision === "NO-GO") {
    // ::error in the release lane, where NO-GO fails the job; ::warning in
    // the pr lane, which reports but does not block.
    const level = readiness.lane === "release" ? "error" : "warning";
    return `::${level} ${title}::NO-GO: ${counts}. First blocker: ${readiness.blockers[0]}`;
  }
  return `::notice ${title}::${readiness.release_decision}: ${counts}`;
}

function renderMarkdown(readiness: ReleaseReadiness): string {
  const cell = (value: unknown): string =>
    String(value ?? "missing")
      .replaceAll("|", "\\|")
      .replaceAll("\n", " ");
  const decisionNote: Record<ReleaseDecision, string> = {
    GO: "Every required item has evidence and none failed",
    "NO-GO":
      readiness.lane === "release"
        ? "A release blocker failed or its evidence is missing"
        : "A collected item failed. This is a real failure, not missing evidence",
    ADVISORY:
      "Partial evidence: nothing collected here failed, and the items not collected are proven by the checks named below",
  };
  const q = readiness.quality;
  const s = readiness.security;
  const r = readiness.reliability;
  const d = readiness.data_integrity;
  const t = readiness.thresholds;
  const ev = readiness.evidence;
  const criticalRate =
    q.critical_path_missing_suites.length > 0 &&
    q.critical_path_pass_rate !== "missing"
      ? `${q.critical_path_pass_rate} of executed (not collected: ${q.critical_path_missing_suites.join(", ")})`
      : q.critical_path_pass_rate;
  const rows: Array<[string, unknown, string, string]> = [
    [
      "Critical path pass rate",
      criticalRate,
      `>= ${t.min_critical_path_pass_rate}`,
      `${ev.junitApi}, ${ev.playwrightE2e}, ${ev.junitOcr}`,
    ],
    [
      "Critical path tests",
      `${q.critical_path_tests} (${q.total_tests} total, ${q.failed_tests} failed, ${q.skipped_tests} skipped)`,
      "passed",
      "api, e2e, ocr",
    ],
    ["Contract tests", q.contract_tests, "passed", ev.junitContract],
    ["Flake rate", q.flake_rate, `<= ${t.max_flake_rate}`, ev.flake],
    ["Secrets found", s.secrets_found, "0", ev.gitleaks],
    ["SAST blockers", s.sast_blockers, "0", ev.semgrep],
    ["Critical dependency vulns", s.critical_dependency_vulns, "0", ev.trivyFs],
    [
      "Critical container vulns",
      s.critical_container_vulns,
      "0",
      ev.trivyImages,
    ],
    [
      "SBOM generated",
      s.sbom_generated,
      "true",
      `${ev.sbomCycloneDx}, ${ev.sbomSpdx}`,
    ],
    ["IDOR tests", s.idor_tests, "passed", ev.playwrightSecurity],
    [
      "Sensitive log leakage",
      s.sensitive_log_leakage,
      "not_detected",
      ev.playwrightSecurity,
    ],
    [
      "p95 upload latency (ms)",
      r.p95_upload_latency_ms,
      `<= ${t.max_p95_latency_ms}`,
      ev.performance,
    ],
    ["Error rate", r.error_rate, `<= ${t.max_error_rate}`, ev.performance],
    [
      "OCR p95 latency (ms)",
      r.ocr_p95_latency_ms,
      `<= ${t.max_ocr_p95_latency_ms}`,
      ev.ocrQuality,
    ],
    ["OCR quality", r.ocr_quality, "passed", ev.ocrQuality],
    ["DB smoke", d.db_smoke, "passed", ev.junitDb],
    ["Audit sequence", d.audit_sequence, "passed", ev.audit],
    [
      "Unapproved AI-generated tests",
      readiness.ai_generated_tests.unapproved_tests,
      "0",
      "tests/reports/generated-test-review.json",
    ],
  ];
  const lines = [
    `## Release readiness: ${readiness.release_decision}`,
    "",
    `Lane: ${readiness.lane}. ${decisionNote[readiness.release_decision]}.`,
    "",
  ];
  const list = (heading: string, items: string[]): void => {
    lines.push(`### ${heading} (${items.length})`, "");
    lines.push(
      ...(items.length > 0 ? items.map((item) => `- ${item}`) : ["- none"]),
      "",
    );
  };
  list("Blockers", readiness.blockers);
  list("Warnings", readiness.warnings);
  if (readiness.lane === "pr") {
    lines.push(
      `### Not collected in this lane (${readiness.not_collected.length})`,
      "",
    );
    if (readiness.not_collected.length === 0) {
      lines.push("- none", "");
    } else {
      lines.push("| Item | Checked by |", "| --- | --- |");
      lines.push(
        ...readiness.not_collected.map(
          (entry) => `| ${cell(entry.item)} | ${cell(entry.checked_by)} |`,
        ),
        "",
      );
    }
  }
  lines.push(
    "### Metrics",
    "",
    "| Metric | Value | Required | Source |",
    "| --- | --- | --- | --- |",
  );
  lines.push(
    ...rows.map(
      ([name, value, required, source]) =>
        `| ${name} | ${cell(value)} | ${cell(required)} | ${cell(source)} |`,
    ),
  );
  lines.push("", `Generated ${readiness.generated_at}.`, "");
  return lines.join("\n");
}

function writePrometheusEvidence(
  path: string,
  readiness: ReleaseReadiness,
  values: {
    criticalPassRate: number | null;
    flakeRate: number | null;
    blockerGates: string[];
  },
): void {
  mkdirSync(dirname(path), { recursive: true });
  const gateCounts = values.blockerGates.reduce<Record<string, number>>(
    (counts, gate) => {
      counts[gate] = (counts[gate] ?? 0) + 1;
      return counts;
    },
    {},
  );
  const lines = [
    "# HELP critical_path_pass_rate Most recent critical path pass rate as a ratio.",
    "# TYPE critical_path_pass_rate gauge",
    `critical_path_pass_rate ${values.criticalPassRate === null ? 0 : values.criticalPassRate / 100}`,
    "# HELP test_flake_rate Most recent observed test flake rate as a ratio.",
    "# TYPE test_flake_rate gauge",
    `test_flake_rate ${values.flakeRate === null ? 0 : values.flakeRate / 100}`,
    "# HELP release_gate_failures_total Release gate failures by gate category.",
    "# TYPE release_gate_failures_total counter",
    ...Object.entries(gateCounts).map(
      ([gate, count]) =>
        `release_gate_failures_total{gate="${escapePromLabel(gate)}"} ${count}`,
    ),
    "# HELP release_readiness_decision Current release decision, 1 for GO and 0 for NO-GO.",
    "# TYPE release_readiness_decision gauge",
    `release_readiness_decision ${readiness.release_decision === "GO" ? 1 : 0}`,
  ];
  writeFileSync(path, `${lines.join("\n")}\n`);
}

function classifyBlocker(blocker: string): string {
  const text = blocker.toLowerCase();
  if (
    text.includes("secret") ||
    text.includes("sast") ||
    text.includes("security") ||
    text.includes("vulnerability") ||
    text.includes("sbom") ||
    text.includes("idor")
  ) {
    return "security";
  }
  if (
    text.includes("latency") ||
    text.includes("error rate") ||
    text.includes("ocr")
  ) {
    return "reliability";
  }
  if (text.includes("db") || text.includes("audit") || text.includes("data")) {
    return "data_integrity";
  }
  if (text.includes("generated test") || text.includes("ai-generated")) {
    return "ai_generated_tests";
  }
  return "quality";
}

function escapePromLabel(value: string): string {
  return value
    .replaceAll("\\", "\\\\")
    .replaceAll('"', '\\"')
    .replaceAll("\n", "\\n");
}
