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

// reason: "elsewhere" = another check collects it (checked_by names it);
// "not_needed" = no area this change touches reads it (pr lane with a plan).
type NotCollected = {
  item: string;
  checked_by: string;
  reason: "elsewhere" | "not_needed";
};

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
  // A count is null when its report file is absent: "not collected", never 0.
  security: {
    secrets_found: number | null;
    sast_blockers: number | null;
    critical_dependency_vulns: number | null;
    critical_container_vulns: number | null;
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
  metrics: Metric[];
  evidence: Record<string, string>;
};

// One row of the metrics table, with the status the Markdown marks:
//   passed         🟢 evidence present and within the requirement
//   failed         🔴 evidence present and outside the requirement
//   missing        🔴 (level block) or 🟠 (level warn): required here, absent
//   not_collected  🟡 not produced in this lane; another check produces it
//   not_needed     ⚪ no area this change touches reads it (pr lane with a plan)
//   info           ⚪ informational, no requirement set
type MetricStatus =
  "passed" | "failed" | "missing" | "not_collected" | "not_needed" | "info";
type MetricLevel = "block" | "warn" | "info";
type Metric = {
  metric: string;
  value: string;
  required: string;
  source: string;
  status: MetricStatus;
  level: MetricLevel;
  note: string;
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

const NOT_NEEDED =
  "not needed for this change: no area it touches reads it (the release lane on main always runs it)";

// pr lane only: the merge gate plan lists the reports this change needs
// (merge-gate.yml downloads it to reports/merge-gate-plan.json). With it, a
// report the change needs but did not get is a blocker, and one it does not
// need reads "not needed". Without it (the release-gates.yml advisory job),
// anything absent reads "not collected here".
const planPath = argValue("--plan") ?? "reports/merge-gate-plan.json";
const plannedReports: Set<string> | null =
  lane === "pr" ? readPlanReports(planPath) : null;

type MissingKind = "required" | "not_needed" | "elsewhere";

/** What absent evidence means here. planReport: the plan entry that selects it. */
function missingKind(planReport: string | null): MissingKind {
  if (lane === "release") return "required";
  if (plannedReports && planReport) {
    return plannedReports.has(planReport) ? "required" : "not_needed";
  }
  return "elsewhere";
}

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
// null when the report is absent. Before, an absent report counted as 0, so
// a run that never scanned read "Secrets found: 0".
const secretsFound = countSarifResults(evidence.gitleaks);
const sastBlockers = countSarifResults(evidence.semgrep, ["error"]);
const dependencyCriticals = countTrivyCriticals(evidence.trivyFs);
const containerCriticals = countTrivyCriticals(evidence.trivyImages);
const unitCoverage = readCoverageLineRate("reports/coverage-unit.xml");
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

// The plan entry that selects each critical path suite in the merge gate.
const CRITICAL_REPORTS: Record<string, string> = {
  api: evidence.junitApi,
  e2e: evidence.playwrightE2e,
  ocr: evidence.junitOcr,
};

// Each check is split in two: a failure (blockOn) blocks in both lanes;
// missing evidence (requireEvidence) blocks in the release lane, and in the
// pr lane blocks only when the plan says this change needs it; otherwise it
// is listed as not collected. The release-lane messages are unchanged.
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
      requireEvidence(
        true,
        "Critical path test evidence is missing",
        `Critical path tests (${suite})`,
        CHECKED_BY.stack,
        CRITICAL_REPORTS[suite] ?? null,
      );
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
  evidence.junitContract,
);
blockOn(ocr.status === "failed", "OCR validation tests are not passing");
requireEvidence(
  ocr.status === "missing",
  "OCR validation tests are not passing",
  "OCR validation tests",
  CHECKED_BY.stack,
  evidence.junitOcr,
);
blockOn(idorStatus === "failed", "IDOR/security access test is not passing");
requireEvidence(
  idorStatus === "missing",
  "IDOR/security access test is not passing",
  "IDOR/security access test",
  CHECKED_BY.stack,
  evidence.playwrightSecurity,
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
  evidence.playwrightSecurity,
);
blockOn(logRedactionStatus === "failed", "Sensitive log leakage is detected");
requireEvidence(
  logRedactionStatus === "missing",
  "Sensitive log redaction evidence is missing",
  "Sensitive log redaction test",
  CHECKED_BY.stack,
  evidence.playwrightSecurity,
);
// The scans and the SBOM have no plan entry: the merge gate delegates them
// to the security-gates.yml required checks, so in the pr lane they always
// read "not collected here, checked by ...".
requireEvidence(
  !existsAndNonEmpty(evidence.gitleaks),
  "Secret scan evidence is missing",
  "Secret scan (gitleaks)",
  CHECKED_BY.secrets,
  null,
);
requireEvidence(
  !existsAndNonEmpty(evidence.semgrep),
  "SAST evidence is missing",
  "SAST (semgrep)",
  CHECKED_BY.sast,
  null,
);
requireEvidence(
  !existsAndNonEmpty(evidence.trivyFs),
  "Dependency/container filesystem scan evidence is missing",
  "Dependency scan (trivy fs)",
  CHECKED_BY.dependencies,
  null,
);
requireEvidence(
  !existsAndNonEmpty(evidence.trivyImages),
  "Container image scan evidence is missing",
  "Container image scan (trivy image)",
  CHECKED_BY.images,
  null,
);
// A report that exists but does not parse is a failure, never a clean scan.
for (const [path, count, label] of [
  [evidence.gitleaks, secretsFound, "Secret scan"],
  [evidence.semgrep, sastBlockers, "SAST"],
  [evidence.trivyFs, dependencyCriticals, "Dependency scan"],
  [evidence.trivyImages, containerCriticals, "Container image scan"],
] as const) {
  blockOn(
    existsAndNonEmpty(path) && count === null,
    `${label} report ${path} is unreadable`,
  );
}
blockOn(
  secretsFound !== null && secretsFound > thresholds.secretsAllowed,
  `${secretsFound} secret finding(s) detected`,
);
blockOn(
  sastBlockers !== null && sastBlockers > 0,
  `${sastBlockers} SAST blocker(s) detected`,
);
blockOn(
  dependencyCriticals !== null &&
    dependencyCriticals > thresholds.maxCriticalDependencyVulns,
  `${dependencyCriticals} critical dependency vulnerability finding(s)`,
);
blockOn(
  containerCriticals !== null &&
    containerCriticals > thresholds.maxCriticalContainerVulns,
  `${containerCriticals} critical container vulnerability finding(s)`,
);
requireEvidence(
  !sbomGenerated,
  "SBOM is missing",
  "SBOM (CycloneDX and SPDX)",
  CHECKED_BY.sbom,
  null,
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
  // tests/api writes tests/reports/api-smoke.json alongside its JUnit report.
  evidence.junitApi,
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
  evidence.junitSecurity,
);
warnOnMissing(
  securityTs.status === "missing",
  "Playwright security evidence is missing",
  "Playwright security suite",
  CHECKED_BY.stack,
  evidence.playwrightSecurity,
);
warnOnMissing(
  performance.p95UploadLatencyMs === null,
  "Performance evidence is missing",
  "Performance (k6)",
  CHECKED_BY.stack,
  evidence.performance,
);
warnOnMissing(
  ocrQuality.status === "missing",
  "OCR quality evidence is missing",
  "OCR quality summary",
  CHECKED_BY.stack,
  // tests/ocr writes the OCR quality summary alongside its JUnit report.
  evidence.junitOcr,
);
// Before, a missing DB smoke report was reported nowhere: no blocker, no
// warning. A failing one still blocks (above).
warnOnMissing(
  db.status === "missing",
  "DB smoke evidence is missing",
  "DB smoke tests",
  CHECKED_BY.stack,
  evidence.junitDb,
);
warnOnMissing(
  flakeRate === null,
  "Flake-rate evidence is missing",
  "Flake rate (e2e retries)",
  "the release lane on main",
  null,
);

const decision: ReleaseDecision =
  blockers.length > 0
    ? "NO-GO"
    : lane === "pr" && notCollected.length > 0
      ? "ADVISORY"
      : "GO";

// Critical path rows: present when every suite ran, or when the only absent
// suites are ones this change does not need (pr lane with a plan).
const criticalMissingKinds = criticalMissingSuites.map((suite) => ({
  suite,
  kind: missingKind(CRITICAL_REPORTS[suite] ?? null),
}));
const criticalRequiredMissing = criticalMissingKinds.find(
  (entry) => entry.kind === "required",
);
const criticalPresent =
  criticalPassRate !== null && criticalRequiredMissing === undefined;
const criticalPlanReport =
  CRITICAL_REPORTS[
    (criticalRequiredMissing ?? criticalMissingKinds[0])?.suite ?? "api"
  ] ?? null;
const criticalNote =
  criticalMissingSuites.length > 0 && criticalPresent
    ? `not run: ${criticalMissingKinds
        .map(
          (entry) =>
            `${entry.suite} (${entry.kind === "not_needed" ? "not needed" : "not collected here"})`,
        )
        .join(", ")}`
    : "";
const criticalFailed =
  api.status === "failed" ||
  e2e.status === "failed" ||
  ocr.status === "failed" ||
  (criticalPassRate !== null &&
    criticalPassRate < thresholds.minCriticalPathPassRate);

const countValue = (count: number | null): string =>
  count === null ? "unreadable" : String(count);

const metrics: Metric[] = [
  metricRow("Critical path pass rate", {
    present: criticalPresent,
    failed: criticalFailed,
    value:
      criticalPassRate === null
        ? "missing"
        : `${formatPercent(criticalPassRate)}${criticalMissingSuites.length > 0 ? " of executed" : ""}`,
    required: `>= ${formatPercent(thresholds.minCriticalPathPassRate)}`,
    source: `${evidence.junitApi}, ${evidence.playwrightE2e}, ${evidence.junitOcr}`,
    level: "block",
    planReport: criticalPlanReport,
    checkedBy: CHECKED_BY.stack,
    note: criticalNote,
  }),
  metricRow("Critical path tests", {
    present: criticalPresent,
    failed: criticalFailed,
    value: `${criticalTotals.total} total, ${criticalTotals.failed} failed, ${criticalTotals.skipped} skipped`,
    required: "all pass",
    source: "api, e2e, ocr",
    level: "block",
    planReport: criticalPlanReport,
    checkedBy: CHECKED_BY.stack,
    note: criticalNote,
  }),
  metricRow("Contract tests", {
    present: contract.status !== "missing",
    failed: contract.status === "failed",
    value: contract.status,
    required: "passed",
    source: evidence.junitContract,
    level: "block",
    planReport: evidence.junitContract,
    checkedBy: CHECKED_BY.stack,
  }),
  metricRow("Flake rate", {
    present: flakeRate !== null,
    failed: flakeRate !== null && flakeRate > thresholds.maxFlakeRate,
    value: flakeRate === null ? "missing" : formatPercent(flakeRate),
    required: `<= ${formatPercent(thresholds.maxFlakeRate)}`,
    source: evidence.flake,
    level: "warn",
    planReport: null,
    checkedBy: "the release lane on main (e2e with one retry)",
  }),
  metricRow("Secrets found", {
    present: existsAndNonEmpty(evidence.gitleaks),
    failed: secretsFound === null || secretsFound > thresholds.secretsAllowed,
    value: countValue(secretsFound),
    required: String(thresholds.secretsAllowed),
    source: evidence.gitleaks,
    level: "block",
    planReport: null,
    checkedBy: CHECKED_BY.secrets,
  }),
  metricRow("SAST blockers", {
    present: existsAndNonEmpty(evidence.semgrep),
    failed: sastBlockers === null || sastBlockers > 0,
    value: countValue(sastBlockers),
    required: "0",
    source: evidence.semgrep,
    level: "block",
    planReport: null,
    checkedBy: CHECKED_BY.sast,
  }),
  metricRow("Critical dependency vulns", {
    present: existsAndNonEmpty(evidence.trivyFs),
    failed:
      dependencyCriticals === null ||
      dependencyCriticals > thresholds.maxCriticalDependencyVulns,
    value: countValue(dependencyCriticals),
    required: String(thresholds.maxCriticalDependencyVulns),
    source: evidence.trivyFs,
    level: "block",
    planReport: null,
    checkedBy: CHECKED_BY.dependencies,
  }),
  metricRow("Critical container vulns", {
    present: existsAndNonEmpty(evidence.trivyImages),
    failed:
      containerCriticals === null ||
      containerCriticals > thresholds.maxCriticalContainerVulns,
    value: countValue(containerCriticals),
    required: String(thresholds.maxCriticalContainerVulns),
    source: evidence.trivyImages,
    level: "block",
    planReport: null,
    checkedBy: CHECKED_BY.images,
  }),
  metricRow("SBOM generated", {
    present: sbomGenerated,
    failed: false,
    value: "yes",
    required: "CycloneDX and SPDX",
    source: `${evidence.sbomCycloneDx}, ${evidence.sbomSpdx}`,
    level: "block",
    planReport: null,
    checkedBy: CHECKED_BY.sbom,
  }),
  metricRow("IDOR tests", {
    present: idorStatus !== "missing",
    failed: idorStatus === "failed",
    value: idorStatus,
    required: "passed",
    source: evidence.playwrightSecurity,
    level: "block",
    planReport: evidence.playwrightSecurity,
    checkedBy: CHECKED_BY.stack,
  }),
  metricRow("Upload validation tests", {
    present: uploadValidationStatus !== "missing",
    failed: uploadValidationStatus === "failed",
    value: uploadValidationStatus,
    required: "passed",
    source: evidence.playwrightSecurity,
    level: "block",
    planReport: evidence.playwrightSecurity,
    checkedBy: CHECKED_BY.stack,
  }),
  metricRow("Sensitive log leakage", {
    present: logRedactionStatus !== "missing",
    failed: logRedactionStatus === "failed",
    value: logRedactionStatus === "failed" ? "detected" : "not detected",
    required: "not detected",
    source: evidence.playwrightSecurity,
    level: "block",
    planReport: evidence.playwrightSecurity,
    checkedBy: CHECKED_BY.stack,
  }),
  metricRow("p95 upload latency (ms)", {
    present: performance.p95UploadLatencyMs !== null,
    failed:
      performance.p95UploadLatencyMs !== null &&
      performance.p95UploadLatencyMs > thresholds.maxP95LatencyMs,
    value: String(performance.p95UploadLatencyMs),
    required: `<= ${thresholds.maxP95LatencyMs}`,
    source: evidence.performance,
    level: "warn",
    planReport: evidence.performance,
    checkedBy: CHECKED_BY.stack,
  }),
  metricRow("Error rate", {
    present: performance.errorRatePercent !== null,
    failed:
      performance.errorRatePercent !== null &&
      performance.errorRatePercent > thresholds.maxErrorRate,
    value:
      performance.errorRatePercent === null
        ? "missing"
        : formatPercent(performance.errorRatePercent),
    required: `<= ${formatPercent(thresholds.maxErrorRate)}`,
    source: evidence.performance,
    level: "warn",
    planReport: evidence.performance,
    checkedBy: CHECKED_BY.stack,
  }),
  metricRow("OCR p95 latency (ms)", {
    present: ocrQuality.p95OcrLatencyMs !== null,
    failed:
      ocrQuality.p95OcrLatencyMs !== null &&
      ocrQuality.p95OcrLatencyMs > thresholds.maxOcrP95LatencyMs,
    value: String(ocrQuality.p95OcrLatencyMs),
    required: `<= ${thresholds.maxOcrP95LatencyMs}`,
    source: evidence.ocrQuality,
    level: "warn",
    planReport: evidence.junitOcr,
    checkedBy: CHECKED_BY.stack,
  }),
  metricRow("OCR quality", {
    present: ocrQuality.status !== "missing",
    failed: ocrQuality.status === "failed",
    value: ocrQuality.status,
    required: "passed",
    source: evidence.ocrQuality,
    level: "warn",
    planReport: evidence.junitOcr,
    checkedBy: CHECKED_BY.stack,
  }),
  metricRow("DB smoke", {
    present: db.status !== "missing",
    failed: db.status === "failed",
    value: db.status,
    required: "passed",
    source: evidence.junitDb,
    level: "warn",
    planReport: evidence.junitDb,
    checkedBy: CHECKED_BY.stack,
  }),
  metricRow("Audit sequence", {
    present: auditSequenceStatus !== "missing",
    failed: auditSequenceStatus === "failed",
    value: auditSequenceStatus,
    required: "passed",
    source: evidence.audit,
    level: "block",
    planReport: evidence.junitApi,
    checkedBy: CHECKED_BY.stack,
  }),
  metricRow("Unapproved AI-generated tests", {
    present: true,
    failed: unapprovedGeneratedTests > 0,
    value: String(unapprovedGeneratedTests),
    required: "0",
    source: "tests/reports/generated-test-review.json",
    level: "block",
    planReport: null,
    checkedBy: "",
  }),
  metricRow("Unit line coverage", {
    present: unitCoverage !== null,
    failed: false,
    value: unitCoverage === null ? "" : formatPercent(unitCoverage),
    required: "no threshold set",
    source: "reports/coverage-unit.xml",
    level: "info",
    planReport: null,
    checkedBy: "",
    note: "merge gate unit job only",
  }),
];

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
  metrics,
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

/** Line coverage (percent) from a Cobertura XML report, or null. */
function readCoverageLineRate(path: string): number | null {
  if (!existsAndNonEmpty(path)) {
    return null;
  }
  const match = readFileSync(path, "utf8").match(
    /<coverage\b[^>]*\bline-rate="([0-9.]+)"/,
  );
  return match ? Number(match[1]) * 100 : null;
}

function readPlanReports(path: string): Set<string> | null {
  const plan = readJson<{ reports?: unknown }>(path);
  if (!plan || !Array.isArray(plan.reports)) {
    return null;
  }
  return new Set(
    plan.reports.filter((item): item is string => typeof item === "string"),
  );
}

function countSarifResults(path: string, levels?: string[]): number | null {
  const sarif = readJson<{
    runs?: Array<{ results?: Array<{ level?: string }> }>;
  }>(path);
  if (!sarif) {
    // Absent or unparsable. An unparsable report is caught by unreadableScan().
    return null;
  }
  return (
    sarif.runs
      ?.flatMap((run) => run.results ?? [])
      .filter((result) =>
        levels ? levels.includes((result.level ?? "").toLowerCase()) : true,
      ).length ?? 0
  );
}

function countTrivyCriticals(path: string): number | null {
  const report = readJson<{
    Results?: Array<{ Vulnerabilities?: Array<{ Severity?: string }> }>;
  }>(path);
  if (!report) {
    // Absent or unparsable. An unparsable report is caught by unreadableScan().
    return null;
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

// Missing evidence that blocks a release. Release lane: a blocker (message
// unchanged). pr lane: a blocker when the plan says this change needs it,
// otherwise listed as not needed or as collected by another check.
function requireEvidence(
  missing: boolean,
  blocker: string,
  item: string,
  checkedBy: string,
  planReport: string | null,
): void {
  if (!missing) {
    return;
  }
  const kind = missingKind(planReport);
  if (kind === "required") {
    blockers.push(
      lane === "release"
        ? blocker
        : `${item}: evidence is missing, and this change needs it`,
    );
  } else {
    pushNotCollected(item, checkedBy, kind);
  }
}

// Missing evidence that only warns: the same split, with a warning in place
// of a blocker.
function warnOnMissing(
  missing: boolean,
  warning: string,
  item: string,
  checkedBy: string,
  planReport: string | null,
): void {
  if (!missing) {
    return;
  }
  const kind = missingKind(planReport);
  if (kind === "required") {
    warnings.push(
      lane === "release"
        ? warning
        : `${item}: evidence is missing, and this change needs it`,
    );
  } else {
    pushNotCollected(item, checkedBy, kind);
  }
}

function pushNotCollected(
  item: string,
  checkedBy: string,
  kind: "not_needed" | "elsewhere",
): void {
  notCollected.push({
    item,
    checked_by: kind === "not_needed" ? NOT_NEEDED : checkedBy,
    reason: kind,
  });
}

/**
 * One metrics row. present: its evidence exists. failed: it exists and
 * misses the requirement. level: what missing evidence means in the release
 * lane (block or warn); "info" rows have no requirement.
 */
function metricRow(
  metric: string,
  options: {
    present: boolean;
    failed: boolean;
    value: string;
    required: string;
    source: string;
    level: MetricLevel;
    planReport: string | null;
    checkedBy: string;
    note?: string;
  },
): Metric {
  const base = {
    metric,
    required: options.required,
    source: options.source,
    level: options.level,
  };
  if (!options.present) {
    if (options.level === "info") {
      return {
        ...base,
        value: "not collected",
        status: "info",
        note: options.note ?? "",
      };
    }
    const kind = missingKind(options.planReport);
    if (kind === "required") {
      return {
        ...base,
        value: "missing",
        status: "missing",
        note:
          options.level === "warn"
            ? "warning only, does not block"
            : lane === "release"
              ? "blocks the release"
              : "this change needs it",
      };
    }
    if (kind === "not_needed") {
      return {
        ...base,
        value: "not needed",
        status: "not_needed",
        note: "no area this change touches reads it",
      };
    }
    return {
      ...base,
      value: "not collected",
      status: "not_collected",
      note: `checked by ${options.checkedBy}`,
    };
  }
  if (options.level === "info") {
    return {
      ...base,
      value: options.value,
      status: "info",
      note: options.note ?? "",
    };
  }
  return {
    ...base,
    value: options.value,
    status: options.failed ? "failed" : "passed",
    note: options.note ?? "",
  };
}

/**
 * A timestamp for people: 12-hour clock with AM/PM in REPORT_TIMEZONE (an
 * IANA name such as America/New_York), plus UTC so it is never ambiguous.
 * The report is rendered once on the runner, so it cannot follow each
 * viewer's timezone; the workflows set REPORT_TIMEZONE. Unset or invalid
 * falls back to UTC. The JSON keeps the ISO UTC value for machines.
 */
function formatDisplayTime(iso: string): string {
  const date = new Date(iso);
  const format = (timeZone: string): string =>
    new Intl.DateTimeFormat("en-US", {
      timeZone,
      month: "short",
      day: "numeric",
      year: "numeric",
      hour: "numeric",
      minute: "2-digit",
      second: "2-digit",
      hour12: true,
      timeZoneName: "short",
    }).format(date);
  const utc = format("UTC");
  const zone = process.env.REPORT_TIMEZONE?.trim();
  if (!zone || zone === "UTC") {
    return utc;
  }
  try {
    return `${format(zone)} (${utc})`;
  } catch {
    return `${utc} (REPORT_TIMEZONE "${zone}" is not a valid timezone)`;
  }
}

function metricMarker(row: Metric): string {
  switch (row.status) {
    case "passed":
      return "🟢 passed";
    case "failed":
      return "🔴 failed";
    case "missing":
      return row.level === "warn" ? "🟠 missing" : "🔴 missing";
    case "not_collected":
      return "🟡 not collected here";
    case "not_needed":
      return "⚪ not needed";
    case "info":
      return "⚪ info";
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
      "Partial evidence: nothing collected here failed. Items not collected are either proven by the checks named below or not needed for this change",
  };
  const decisionIcon: Record<ReleaseDecision, string> = {
    GO: "🟢",
    "NO-GO": "🔴",
    ADVISORY: "🟡",
  };
  const lines = [
    `## ${decisionIcon[readiness.release_decision]} Release readiness: ${readiness.release_decision}`,
    "",
    `Lane: ${readiness.lane}. ${decisionNote[readiness.release_decision]}.`,
    "",
    "Legend: 🟢 passed · 🔴 failed, or required here and missing · 🟠 missing, warning only · " +
      "🟡 not collected here, another check produces it · ⚪ not needed for this change, or informational",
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
    const elsewhere = readiness.not_collected.filter(
      (entry) => entry.reason === "elsewhere",
    );
    const notNeeded = readiness.not_collected.filter(
      (entry) => entry.reason === "not_needed",
    );
    lines.push(`### 🟡 Not collected in this lane (${elsewhere.length})`, "");
    if (elsewhere.length === 0) {
      lines.push("- none", "");
    } else {
      lines.push("| Item | Checked by |", "| --- | --- |");
      lines.push(
        ...elsewhere.map(
          (entry) => `| ${cell(entry.item)} | ${cell(entry.checked_by)} |`,
        ),
        "",
      );
    }
    if (notNeeded.length > 0) {
      lines.push(
        `### ⚪ Not needed for this change (${notNeeded.length})`,
        "",
        "No area this change touches reads these, so the merge gate did not run them. The release lane on main always does.",
        "",
        ...notNeeded.map((entry) => `- ${entry.item}`),
        "",
      );
    }
  }
  lines.push(
    "### Metrics",
    "",
    "| Status | Metric | Value | Required | Source | Note |",
    "| --- | --- | --- | --- | --- | --- |",
  );
  lines.push(
    ...readiness.metrics.map(
      (row) =>
        `| ${metricMarker(row)} | ${cell(row.metric)} | ${cell(row.value)} | ${cell(row.required)} | ${cell(row.source)} | ${cell(row.note)} |`,
    ),
  );
  lines.push("", `Generated ${formatDisplayTime(readiness.generated_at)}.`, "");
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
