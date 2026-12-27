// Tier-based gate policy: loads security/policies/risk-model.yml and
// waivers.yml, decides which risk areas a change touches, reads the evidence
// for each area, and turns the result into block / warn / pass per tier.
//
// Everything here is side-effect free apart from reading files, so
// tests/gates/tier-gate.test.ts can drive every case from fixtures.

import { existsSync, readFileSync } from "node:fs";
import { basename, join } from "node:path";
import { parse } from "yaml";

export const TIERS = ["P0", "P1", "P2"] as const;
export type Tier = (typeof TIERS)[number];
export type Action = "block" | "warn" | "ignore";

export type Evidence =
  | { kind: "junit"; report: string; tests: string[] }
  | { kind: "playwright"; report: string; specs: string[]; projects?: string[] }
  | { kind: "performance"; report: string }
  | { kind: "required_check"; check: string };

export type Area = {
  name: string;
  tier: Tier;
  owner: string;
  paths: string[];
  evidence: Evidence[];
};

export type TierRule = {
  on_fail: Action;
  on_missing: Action;
  waivable: boolean;
};

export type RiskPolicy = {
  tierRules: Record<Tier, TierRule>;
  areas: Area[];
  runtimePaths: string[];
  gatePaths: string[];
  maxWaiverDays: number;
  thresholds: Record<string, number>;
};

export type Waiver = {
  area: string;
  reason: string;
  issue: string;
  owner: string;
  expires: string;
};

export type EvidenceStatus = "passed" | "failed" | "missing" | "delegated";
export type AreaStatus =
  "passed" | "failed" | "missing" | "delegated" | "not_applicable";
export type AreaResult = "pass" | "block" | "warn" | "ignore";

export type EvidenceOutcome = {
  kind: Evidence["kind"];
  ref: string;
  status: EvidenceStatus;
  detail: string;
};

export type AreaOutcome = {
  name: string;
  tier: Tier;
  owner: string;
  applicable: boolean;
  reasons: string[];
  status: AreaStatus;
  result: AreaResult;
  waived: boolean;
  evidence: EvidenceOutcome[];
};

export type GateReport = {
  decision: "PASS" | "BLOCK";
  mode: "pr" | "release";
  generated_at: string;
  changed_files: number;
  areas: AreaOutcome[];
  blockers: string[];
  warnings: string[];
};

const ACTIONS: Action[] = ["block", "warn", "ignore"];

// ---------------------------------------------------------------------------
// Loading and validation
// ---------------------------------------------------------------------------

export function loadRiskPolicy(
  path = "security/policies/risk-model.yml",
): RiskPolicy {
  return parseRiskPolicy(readFileSync(path, "utf8"));
}

export function parseRiskPolicy(text: string): RiskPolicy {
  const raw = asRecord(parse(text), "risk model");
  const problems: string[] = [];

  const riskTiers = asRecord(raw.risk_tiers, "risk_tiers");
  const tierOf = new Map<string, Tier>();
  for (const tier of TIERS) {
    const entry = riskTiers[tier] as Record<string, unknown> | undefined;
    const names = Array.isArray(entry?.areas)
      ? (entry.areas as unknown[])
      : null;
    if (!names) {
      problems.push(`risk_tiers.${tier}.areas must be a list`);
      continue;
    }
    for (const name of names) {
      if (typeof name !== "string") {
        problems.push(`risk_tiers.${tier}.areas contains a non-string entry`);
      } else if (tierOf.has(name)) {
        problems.push(`area "${name}" is listed under more than one tier`);
      } else {
        tierOf.set(name, tier);
      }
    }
  }

  const policyRaw = asRecord(raw.tier_policy, "tier_policy");
  const tierRules = {} as Record<Tier, TierRule>;
  for (const tier of TIERS) {
    const rule = policyRaw[tier] as Record<string, unknown> | undefined;
    const onFail = rule?.on_fail as Action;
    const onMissing = rule?.on_missing as Action;
    if (
      !rule ||
      !ACTIONS.includes(onFail) ||
      !ACTIONS.includes(onMissing) ||
      typeof rule.waivable !== "boolean"
    ) {
      problems.push(
        `tier_policy.${tier} needs on_fail and on_missing (block|warn|ignore) and waivable (true|false)`,
      );
      continue;
    }
    tierRules[tier] = {
      on_fail: onFail,
      on_missing: onMissing,
      waivable: rule.waivable,
    };
  }
  // Governance (docs/system-design/release-governance.md): missing P0
  // evidence is a blocker and P0 failures cannot be waived. Refuse a policy
  // that quietly relaxes that, rather than enforcing a weaker gate.
  const p0 = tierRules.P0;
  if (
    p0 &&
    (p0.on_fail !== "block" || p0.on_missing !== "block" || p0.waivable)
  ) {
    problems.push(
      "tier_policy.P0 must be on_fail: block, on_missing: block, waivable: false",
    );
  }

  const areasRaw = asRecord(raw.areas, "areas");
  const areas: Area[] = [];
  for (const [name, tier] of tierOf) {
    const entry = areasRaw[name] as Record<string, unknown> | undefined;
    if (!entry) {
      problems.push(
        `area "${name}" is in risk_tiers but has no entry under areas`,
      );
      continue;
    }
    const paths = stringList(entry.paths);
    if (!paths) problems.push(`areas.${name}.paths must be a list of globs`);
    if (!Array.isArray(entry.evidence))
      problems.push(`areas.${name}.evidence must be a list`);
    const evidence = Array.isArray(entry.evidence)
      ? entry.evidence.flatMap((item, index) => {
          const parsed = parseEvidence(item);
          if (typeof parsed === "string") {
            problems.push(`areas.${name}.evidence[${index}]: ${parsed}`);
            return [];
          }
          return [parsed];
        })
      : [];
    areas.push({
      name,
      tier,
      owner: typeof entry.owner === "string" ? entry.owner : "unassigned",
      paths: paths ?? [],
      evidence,
    });
  }
  for (const name of Object.keys(areasRaw)) {
    if (!tierOf.has(name))
      problems.push(`areas.${name} is not listed under any risk tier`);
  }

  const mergeGate = asRecord(raw.merge_gate, "merge_gate");
  const runtimePaths = stringList(mergeGate.runtime_paths);
  const gatePaths = stringList(mergeGate.gate_paths);
  if (!runtimePaths)
    problems.push("merge_gate.runtime_paths must be a list of globs");
  if (!gatePaths)
    problems.push("merge_gate.gate_paths must be a list of globs");
  const maxWaiverDays = mergeGate.max_waiver_days;
  if (typeof maxWaiverDays !== "number" || maxWaiverDays <= 0) {
    problems.push("merge_gate.max_waiver_days must be a positive number");
  }

  const thresholds = parseThresholds(raw.release_thresholds, problems);

  if (problems.length > 0) {
    throw new Error(`Invalid risk model:\n  - ${problems.join("\n  - ")}`);
  }
  return {
    tierRules,
    areas,
    runtimePaths: runtimePaths ?? [],
    gatePaths: gatePaths ?? [],
    maxWaiverDays: maxWaiverDays as number,
    thresholds,
  };
}

/**
 * Release thresholds only. Used by the release scorecard and the security
 * gate, which need the numbers but not the area model. Returns null when the
 * policy file does not exist, so callers can keep their built-in defaults.
 */
export function loadReleaseThresholds(
  path = "security/policies/risk-model.yml",
): Record<string, number> | null {
  if (!existsSync(path)) return null;
  const raw = asRecord(parse(readFileSync(path, "utf8")), "risk model");
  const problems: string[] = [];
  const thresholds = parseThresholds(raw.release_thresholds, problems);
  if (problems.length > 0) {
    throw new Error(`Invalid risk model:\n  - ${problems.join("\n  - ")}`);
  }
  return thresholds;
}

function parseThresholds(
  value: unknown,
  problems: string[],
): Record<string, number> {
  if (!value || typeof value !== "object") {
    problems.push("release_thresholds must be a mapping");
    return {};
  }
  const thresholds: Record<string, number> = {};
  for (const [key, number] of Object.entries(
    value as Record<string, unknown>,
  )) {
    if (typeof number !== "number" || !Number.isFinite(number)) {
      problems.push(`release_thresholds.${key} must be a number`);
    } else {
      thresholds[key] = number;
    }
  }
  return thresholds;
}

function parseEvidence(item: unknown): Evidence | string {
  if (!item || typeof item !== "object") return "must be a mapping";
  const entry = item as Record<string, unknown>;
  switch (entry.kind) {
    case "junit": {
      const tests = stringList(entry.tests);
      if (typeof entry.report !== "string" || !tests || tests.length === 0) {
        return "junit evidence needs report and a non-empty tests list";
      }
      return { kind: "junit", report: entry.report, tests };
    }
    case "playwright": {
      const specs = stringList(entry.specs);
      if (typeof entry.report !== "string" || !specs || specs.length === 0) {
        return "playwright evidence needs report and a non-empty specs list";
      }
      if (entry.projects === undefined) {
        return { kind: "playwright", report: entry.report, specs };
      }
      const projects = stringList(entry.projects);
      if (!projects || projects.length === 0) {
        return "playwright projects, when given, must be a non-empty list";
      }
      return { kind: "playwright", report: entry.report, specs, projects };
    }
    case "performance":
      if (typeof entry.report !== "string")
        return "performance evidence needs report";
      return { kind: "performance", report: entry.report };
    case "required_check":
      if (typeof entry.check !== "string" || entry.check.length === 0)
        return "required_check evidence needs check";
      return { kind: "required_check", check: entry.check };
    default:
      return `unknown evidence kind "${String(entry.kind)}"`;
  }
}

// ---------------------------------------------------------------------------
// Waivers
// ---------------------------------------------------------------------------

export function loadWaivers(path = "security/policies/waivers.yml"): unknown[] {
  if (!existsSync(path)) return [];
  const raw = parse(readFileSync(path, "utf8")) as Record<
    string,
    unknown
  > | null;
  if (raw === null || raw === undefined) return [];
  if (typeof raw !== "object" || !Array.isArray(raw.waivers)) {
    throw new Error(`${path} must contain a "waivers" list`);
  }
  return raw.waivers;
}

export function validateWaivers(
  entries: unknown[],
  policy: RiskPolicy,
  today: string,
): { valid: Map<string, Waiver>; problems: string[] } {
  const valid = new Map<string, Waiver>();
  const problems: string[] = [];
  const areas = new Map(policy.areas.map((area) => [area.name, area]));
  const todayMs = Date.parse(`${today}T00:00:00Z`);

  entries.forEach((item, index) => {
    const label = `waiver #${index + 1}`;
    if (!item || typeof item !== "object") {
      problems.push(`${label} ignored: must be a mapping`);
      return;
    }
    const entry = item as Record<string, unknown>;
    const expires =
      entry.expires instanceof Date
        ? entry.expires.toISOString().slice(0, 10)
        : entry.expires;
    const waiver = {
      area: entry.area,
      reason: entry.reason,
      issue: entry.issue,
      owner: entry.owner,
      expires,
    };
    const missing = (Object.keys(waiver) as Array<keyof typeof waiver>).filter(
      (key) =>
        typeof waiver[key] !== "string" ||
        (waiver[key] as string).trim() === "",
    );
    if (missing.length > 0) {
      problems.push(`${label} ignored: missing ${missing.join(", ")}`);
      return;
    }
    const w = waiver as Waiver;
    const area = areas.get(w.area);
    if (!area) {
      problems.push(`${label} ignored: unknown area "${w.area}"`);
      return;
    }
    if (!policy.tierRules[area.tier].waivable) {
      problems.push(
        `${label} ignored: ${w.area} is ${area.tier}, and ${area.tier} cannot be waived`,
      );
      return;
    }
    if (!/^https:\/\/\S+$/.test(w.issue)) {
      problems.push(`${label} ignored: issue must be an https link`);
      return;
    }
    const expiresMs = /^\d{4}-\d{2}-\d{2}$/.test(w.expires)
      ? Date.parse(`${w.expires}T00:00:00Z`)
      : NaN;
    if (Number.isNaN(expiresMs)) {
      problems.push(`${label} ignored: expires must be a YYYY-MM-DD date`);
      return;
    }
    if (expiresMs < todayMs) {
      problems.push(`${label} ignored: expired on ${w.expires}`);
      return;
    }
    const maxMs = todayMs + policy.maxWaiverDays * 86_400_000;
    if (expiresMs > maxMs) {
      problems.push(
        `${label} ignored: expires ${w.expires} is more than ${policy.maxWaiverDays} days ahead`,
      );
      return;
    }
    valid.set(w.area, w);
  });

  return { valid, problems };
}

// ---------------------------------------------------------------------------
// Applicability
// ---------------------------------------------------------------------------

export function globToRegExp(glob: string): RegExp {
  let pattern = "";
  for (let i = 0; i < glob.length; i += 1) {
    const char = glob[i] ?? "";
    if (char === "*") {
      if (glob[i + 1] === "*") {
        if (glob[i + 2] === "/") {
          pattern += "(?:.*/)?";
          i += 2;
        } else {
          pattern += ".*";
          i += 1;
        }
      } else {
        pattern += "[^/]*";
      }
    } else if (char === "?") {
      pattern += "[^/]";
    } else {
      pattern += char.replace(/[.+^${}()|[\]\\]/g, "\\$&");
    }
  }
  return new RegExp(`^${pattern}$`);
}

export function matchesAny(file: string, globs: string[]): boolean {
  return globs.some((glob) => globToRegExp(glob).test(file));
}

/**
 * Which areas a change touches, and why. `changedFiles === null` means the
 * diff could not be computed; that fails closed and applies every area.
 */
export function applicableAreas(
  policy: RiskPolicy,
  changedFiles: string[] | null,
  options: { all?: boolean } = {},
): Map<string, string[]> {
  const result = new Map<string, string[]>();
  for (const area of policy.areas) {
    if (options.all) {
      result.set(area.name, ["release lane evaluates every area"]);
      continue;
    }
    if (changedFiles === null) {
      result.set(area.name, [
        "changed files unknown, so every area applies (fail closed)",
      ]);
      continue;
    }
    const reasons: string[] = [];
    const own = changedFiles.filter((file) => matchesAny(file, area.paths));
    if (own.length > 0) reasons.push(`touches ${summarizeFiles(own)}`);
    if (area.tier === "P0") {
      const runtime = changedFiles.filter((file) =>
        matchesAny(file, policy.runtimePaths),
      );
      const gate = changedFiles.filter((file) =>
        matchesAny(file, policy.gatePaths),
      );
      if (runtime.length > 0 && own.length === 0)
        reasons.push(`P0 runtime change: ${summarizeFiles(runtime)}`);
      if (gate.length > 0) reasons.push(`gate change: ${summarizeFiles(gate)}`);
    }
    if (reasons.length > 0) result.set(area.name, reasons);
  }
  return result;
}

/** Reports written without the running stack (by the merge gate's unit job). */
export const STACKLESS_REPORTS: ReadonlySet<string> = new Set([
  "reports/junit-unit.xml",
]);

/**
 * Every report an applicable area reads, sorted. This is the test selection:
 * merge-gate.yml runs only the suites that write these reports, so a suite
 * whose areas the change does not touch does not run.
 */
export function neededReports(
  policy: RiskPolicy,
  applicable: Map<string, string[]>,
): string[] {
  const reports = new Set<string>();
  for (const area of policy.areas) {
    if (!applicable.has(area.name)) continue;
    for (const evidence of area.evidence)
      if (evidence.kind !== "required_check") reports.add(evidence.report);
  }
  return [...reports].sort();
}

/**
 * True when an applicable area reads a report only the running stack
 * produces: a stack suite, the k6 summary or the chaos scenarios.
 */
export function needsStack(
  policy: RiskPolicy,
  applicable: Map<string, string[]>,
): boolean {
  return neededReports(policy, applicable).some(
    (report) => !STACKLESS_REPORTS.has(report),
  );
}

/**
 * Reports only the scale profile produces (two replicas, Toxiproxy, a
 * 100k-row volume seed). The merge gate switches to that profile only when an
 * applicable area reads one of them.
 */
export const SCALE_REPORTS: ReadonlySet<string> = new Set([
  "reports/junit-scale.xml",
]);

/** True when an applicable area reads a report only the scale profile produces. */
export function needsScale(
  policy: RiskPolicy,
  applicable: Map<string, string[]>,
): boolean {
  return neededReports(policy, applicable).some((report) =>
    SCALE_REPORTS.has(report),
  );
}

function summarizeFiles(files: string[]): string {
  const shown = files.slice(0, 3).join(", ");
  return files.length > 3 ? `${shown} (+${files.length - 3} more)` : shown;
}

// ---------------------------------------------------------------------------
// Evidence
// ---------------------------------------------------------------------------

type JUnitCase = { id: string; state: "passed" | "failed" | "skipped" };
type PlaywrightTest = { file: string; status: string; project: string };

export function evaluateEvidence(
  evidence: Evidence,
  root: string,
  thresholds: Record<string, number>,
): EvidenceOutcome {
  switch (evidence.kind) {
    case "junit":
      return evaluateJUnit(evidence, root);
    case "playwright":
      return evaluatePlaywright(evidence, root);
    case "performance":
      return evaluatePerformance(evidence, root, thresholds);
    case "required_check":
      return {
        kind: "required_check",
        ref: evidence.check,
        status: "delegated",
        detail: `enforced by the required status check "${evidence.check}"`,
      };
  }
}

function evaluateJUnit(
  evidence: { report: string; tests: string[] },
  root: string,
): EvidenceOutcome {
  const base = { kind: "junit" as const, ref: evidence.report };
  const xml = readText(join(root, evidence.report));
  if (xml === null)
    return {
      ...base,
      status: "missing",
      detail: `${evidence.report} not found or empty`,
    };
  const cases = parseJUnitCases(xml);
  return combineSelectors(
    base,
    evidence.tests.map((selector) => {
      const matched = cases.filter((testCase) =>
        testCase.id.includes(selector),
      );
      return selectorOutcome(
        selector,
        matched.map((testCase) => testCase.state),
      );
    }),
  );
}

export function parseJUnitCases(xml: string): JUnitCase[] {
  const cases: JUnitCase[] = [];
  const pattern = /<testcase\b([^>]*?)(?:\/>|>([\s\S]*?)<\/testcase>)/g;
  for (const match of xml.matchAll(pattern)) {
    const attrs = Object.fromEntries(
      [...(match[1] ?? "").matchAll(/([\w:-]+)="([^"]*)"/g)].map((attr) => [
        attr[1],
        attr[2],
      ]),
    );
    const body = match[2] ?? "";
    const state = /<(failure|error)\b/.test(body)
      ? "failed"
      : /<skipped\b/.test(body)
        ? "skipped"
        : "passed";
    cases.push({
      id: `${attrs.classname ?? ""}.${attrs.name ?? ""} ${attrs.file ?? ""}`,
      state,
    });
  }
  return cases;
}

/**
 * Each spec must have run, and passed, in the report. With `projects`, each
 * spec must have run in every named Playwright project (browser): a spec that
 * passed in chromium but never ran in webkit is missing evidence for webkit,
 * not a pass.
 */
function evaluatePlaywright(
  evidence: { report: string; specs: string[]; projects?: string[] },
  root: string,
): EvidenceOutcome {
  const base = { kind: "playwright" as const, ref: evidence.report };
  const text = readText(join(root, evidence.report));
  if (text === null)
    return {
      ...base,
      status: "missing",
      detail: `${evidence.report} not found or empty`,
    };
  let report: unknown;
  try {
    report = JSON.parse(text);
  } catch {
    return {
      ...base,
      status: "missing",
      detail: `${evidence.report} is not valid JSON`,
    };
  }
  const tests = collectPlaywrightTests(report);
  const selectors = evidence.specs.flatMap((spec) =>
    evidence.projects
      ? evidence.projects.map((project) => ({ spec, project }))
      : [{ spec, project: null as string | null }],
  );
  return combineSelectors(
    base,
    selectors.map(({ spec, project }) => {
      const matched = tests.filter(
        (test) =>
          (test.file === spec || basename(test.file) === spec) &&
          (project === null || test.project === project),
      );
      return selectorOutcome(
        project === null ? spec : `${spec} [${project}]`,
        matched.map((test) =>
          test.status === "skipped"
            ? "skipped"
            : test.status === "unexpected"
              ? "failed"
              : "passed",
        ),
      );
    }),
  );
}

export function collectPlaywrightTests(report: unknown): PlaywrightTest[] {
  const tests: PlaywrightTest[] = [];
  const visitSuite = (suite: Record<string, unknown>, file: string): void => {
    const suiteFile = typeof suite.file === "string" ? suite.file : file;
    for (const spec of asList(suite.specs)) {
      const specFile = typeof spec.file === "string" ? spec.file : suiteFile;
      for (const test of asList(spec.tests)) {
        tests.push({
          file: specFile,
          status: typeof test.status === "string" ? test.status : "unexpected",
          project: typeof test.projectName === "string" ? test.projectName : "",
        });
      }
    }
    for (const child of asList(suite.suites)) visitSuite(child, suiteFile);
  };
  for (const suite of asList(
    (report as Record<string, unknown> | null)?.suites,
  ))
    visitSuite(suite, "");
  return tests;
}

function evaluatePerformance(
  evidence: { report: string },
  root: string,
  thresholds: Record<string, number>,
): EvidenceOutcome {
  const base = { kind: "performance" as const, ref: evidence.report };
  const text = readText(join(root, evidence.report));
  if (text === null)
    return {
      ...base,
      status: "missing",
      detail: `${evidence.report} not found or empty`,
    };
  let report: Record<string, unknown>;
  try {
    report = JSON.parse(text) as Record<string, unknown>;
  } catch {
    return {
      ...base,
      status: "missing",
      detail: `${evidence.report} is not valid JSON`,
    };
  }
  const p95 = toNumber(
    report.p95_upload_latency_ms ?? report.p95UploadLatencyMs,
  );
  const errorRate = toNumber(report.error_rate ?? report.errorRatePercent);
  if (p95 === null && errorRate === null) {
    return {
      ...base,
      status: "missing",
      detail: "no p95 latency or error rate in the summary",
    };
  }
  const failures: string[] = [];
  const maxP95 = thresholds.max_p95_upload_latency_ms;
  const maxError = thresholds.max_error_rate_percent;
  if (p95 !== null && maxP95 !== undefined && p95 > maxP95)
    failures.push(`p95 ${p95}ms > ${maxP95}ms`);
  if (errorRate !== null && maxError !== undefined && errorRate > maxError) {
    failures.push(`error rate ${errorRate}% > ${maxError}%`);
  }
  return failures.length > 0
    ? { ...base, status: "failed", detail: failures.join("; ") }
    : { ...base, status: "passed", detail: "within release thresholds" };
}

type SelectorOutcome = {
  status: "passed" | "failed" | "missing";
  detail: string;
};

function selectorOutcome(
  selector: string,
  states: Array<"passed" | "failed" | "skipped">,
): SelectorOutcome {
  if (states.length === 0)
    return { status: "missing", detail: `no test matches "${selector}"` };
  const failed = states.filter((state) => state === "failed").length;
  const ran = states.filter((state) => state !== "skipped").length;
  if (failed > 0)
    return {
      status: "failed",
      detail: `"${selector}": ${failed} of ${ran} failed`,
    };
  if (ran === 0)
    return {
      status: "missing",
      detail: `"${selector}": all ${states.length} matching test(s) skipped`,
    };
  return { status: "passed", detail: `"${selector}": ${ran} passed` };
}

function combineSelectors(
  base: { kind: "junit" | "playwright"; ref: string },
  outcomes: SelectorOutcome[],
): EvidenceOutcome {
  const status = outcomes.some((outcome) => outcome.status === "failed")
    ? "failed"
    : outcomes.some((outcome) => outcome.status === "missing")
      ? "missing"
      : "passed";
  const relevant =
    status === "passed"
      ? outcomes
      : outcomes.filter((outcome) => outcome.status === status);
  return {
    ...base,
    status,
    detail: relevant.map((outcome) => outcome.detail).join("; "),
  };
}

// ---------------------------------------------------------------------------
// Decision
// ---------------------------------------------------------------------------

export function evaluateGate(input: {
  policy: RiskPolicy;
  applicable: Map<string, string[]>;
  root: string;
  waivers: Map<string, Waiver>;
  waiverProblems: string[];
  mode: "pr" | "release";
  changedFiles: number;
  now?: Date;
}): GateReport {
  const { policy, applicable, root, waivers, mode } = input;
  const blockers: string[] = [];
  const warnings = input.waiverProblems.map((problem) => `Waiver: ${problem}`);
  const areas: AreaOutcome[] = [];

  for (const area of policy.areas) {
    const reasons = applicable.get(area.name);
    if (!reasons) {
      areas.push({
        ...areaBase(area),
        applicable: false,
        reasons: [],
        status: "not_applicable",
        result: "pass",
        waived: false,
        evidence: [],
      });
      continue;
    }
    const evidence = area.evidence.map((item) =>
      evaluateEvidence(item, root, policy.thresholds),
    );
    const status = areaStatus(evidence);
    const rule = policy.tierRules[area.tier];
    let result: AreaResult =
      status === "failed"
        ? rule.on_fail
        : status === "missing"
          ? rule.on_missing
          : "pass";
    let waived = false;
    const waiver = waivers.get(area.name);
    if (result === "block" && waiver && rule.waivable) {
      result = "warn";
      waived = true;
    }

    const why = evidence
      .filter((item) => item.status === status)
      .map((item) => item.detail);
    const summary =
      area.evidence.length === 0
        ? "no automated evidence is defined"
        : why.join("; ") || status;
    const label = `${area.tier} ${area.name} ${status === "failed" ? "failed" : "has missing evidence"}: ${summary}`;
    if (result === "block") blockers.push(label);
    if (result === "warn") {
      warnings.push(
        waived
          ? `${label} (waived until ${waiver?.expires}, ${waiver?.issue})`
          : label,
      );
    }

    areas.push({
      ...areaBase(area),
      applicable: true,
      reasons,
      status,
      result,
      waived,
      evidence,
    });
  }

  for (const test of unmappedFailures(policy, root)) {
    warnings.push(`Failing test not tied to any risk area: ${test}`);
  }

  return {
    decision: blockers.length > 0 ? "BLOCK" : "PASS",
    mode,
    generated_at: (input.now ?? new Date()).toISOString(),
    changed_files: input.changedFiles,
    areas,
    blockers,
    warnings,
  };
}

/**
 * Failing tests in any report the policy reads that no selector claims.
 * The merge gate only decides on mapped tests; this keeps the rest visible
 * instead of letting a failure pass silently because nobody mapped it.
 */
export function unmappedFailures(policy: RiskPolicy, root: string): string[] {
  const junitSelectors = new Map<string, string[]>();
  const playwrightSpecs = new Map<string, string[]>();
  for (const area of policy.areas) {
    for (const item of area.evidence) {
      if (item.kind === "junit") {
        junitSelectors.set(item.report, [
          ...(junitSelectors.get(item.report) ?? []),
          ...item.tests,
        ]);
      } else if (item.kind === "playwright") {
        playwrightSpecs.set(item.report, [
          ...(playwrightSpecs.get(item.report) ?? []),
          ...item.specs,
        ]);
      }
    }
  }
  const failures: string[] = [];
  for (const [report, selectors] of junitSelectors) {
    const xml = readText(join(root, report));
    if (xml === null) continue;
    for (const testCase of parseJUnitCases(xml)) {
      if (
        testCase.state === "failed" &&
        !selectors.some((selector) => testCase.id.includes(selector))
      ) {
        failures.push(`${testCase.id.trim()} (${report})`);
      }
    }
  }
  for (const [report, specs] of playwrightSpecs) {
    const text = readText(join(root, report));
    if (text === null) continue;
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      continue;
    }
    const failed = collectPlaywrightTests(parsed).filter(
      (test) => test.status === "unexpected",
    );
    for (const test of failed) {
      if (
        !specs.some(
          (spec) => test.file === spec || basename(test.file) === spec,
        )
      ) {
        failures.push(`${test.file} (${report})`);
      }
    }
  }
  return [...new Set(failures)].sort();
}

function areaBase(area: Area): { name: string; tier: Tier; owner: string } {
  return { name: area.name, tier: area.tier, owner: area.owner };
}

function areaStatus(evidence: EvidenceOutcome[]): AreaStatus {
  if (evidence.length === 0) return "missing";
  const own = evidence.filter((item) => item.status !== "delegated");
  if (own.length === 0) return "delegated";
  if (own.some((item) => item.status === "failed")) return "failed";
  if (own.some((item) => item.status === "missing")) return "missing";
  return "passed";
}

// Status markers, the same set as the release scorecard: GitHub Markdown has
// no colored text, so color comes from emoji. The word always follows the
// marker, so the table reads the same without color.
//   🟢 passed  🟠 warning  🔴 blocks  ⚪ not needed for this change
export function renderMarkdown(report: GateReport): string {
  const icon: Record<AreaResult, string> = {
    pass: "🟢 pass",
    block: "🔴 **BLOCK**",
    warn: "🟠 warn",
    ignore: "⚪ ignored",
  };
  const decisionIcon = report.decision === "PASS" ? "🟢" : "🔴";
  const lines = [
    `## ${decisionIcon} Merge gate: ${report.decision}`,
    "",
    `Mode: ${report.mode === "pr" ? "pull request (areas this change touches)" : "release (every area)"}. ` +
      `Changed files: ${report.changed_files}.`,
    "",
    "Legend: 🟢 passed · 🟠 warning, does not block · 🔴 blocks the merge · ⚪ not needed for this change",
    "",
    "| Area | Tier | Status | Result | Why it applies |",
    "| --- | --- | --- | --- | --- |",
  ];
  const order = { block: 0, warn: 1, ignore: 2, pass: 3 };
  const sorted = [...report.areas].sort(
    (a, b) =>
      order[a.result] - order[b.result] ||
      a.tier.localeCompare(b.tier) ||
      a.name.localeCompare(b.name),
  );
  for (const area of sorted) {
    const status = area.status.replace("_", " ");
    // An area this change does not touch is not a pass; it was not needed.
    const result = area.waived
      ? "🟠 warn (waived)"
      : area.status === "not_applicable"
        ? "⚪ not needed"
        : icon[area.result];
    lines.push(
      `| ${area.name} | ${area.tier} | ${status} | ${result} | ${escapeCell(area.reasons.join("; ") || "-")} |`,
    );
  }
  if (report.blockers.length > 0) {
    lines.push(
      "",
      "### Blockers",
      "",
      ...report.blockers.map((item) => `- ${item}`),
    );
  }
  if (report.warnings.length > 0) {
    lines.push(
      "",
      "### Warnings",
      "",
      ...report.warnings.map((item) => `- ${item}`),
    );
  }
  return `${lines.join("\n")}\n`;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function readText(path: string): string | null {
  if (!existsSync(path)) return null;
  const text = readFileSync(path, "utf8");
  return text.trim().length > 0 ? text : null;
}

function asRecord(value: unknown, label: string): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error(`Invalid risk model: ${label} must be a mapping`);
  }
  return value as Record<string, unknown>;
}

function asList(value: unknown): Array<Record<string, unknown>> {
  return Array.isArray(value)
    ? value.filter(
        (item): item is Record<string, unknown> =>
          !!item && typeof item === "object",
      )
    : [];
}

function stringList(value: unknown): string[] | null {
  if (!Array.isArray(value) || value.some((item) => typeof item !== "string"))
    return null;
  return value as string[];
}

function toNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string") {
    const parsed = Number(value.replace("%", ""));
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function escapeCell(value: string): string {
  return value.replaceAll("|", "\\|");
}
