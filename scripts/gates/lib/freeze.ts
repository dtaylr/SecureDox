// Gate freeze: the quality gates, CI workflows and their policies are locked
// to a reviewed baseline (security/policies/gate-freeze.json).
//
// Two layers:
//   files      a SHA-256 for every protected file. Any change, strengthening
//              included, fails `check` until the baseline is regenerated with
//              `update`, so every gate change is a deliberate, reviewed act.
//   snapshot   what the gates enforce, read from those files. `update`
//              compares it with the previous baseline and refuses to record
//              a weakening (a dropped test, tier, check, job or threshold)
//              unless --allow-weakening gives a reason, which is kept in the
//              baseline's approvals list.
//
// The protected list lives here, in a protected file, so shortening it is
// itself a change the freeze catches.

import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { parse } from "yaml";
import { matchesAny } from "./tier-policy.ts";

export const BASELINE_PATH = "security/policies/gate-freeze.json";

/** Files that define what the gates check and how CI runs them. */
export const PROTECTED: string[] = [
  ".github/workflows/**",
  ".github/rulesets/**",
  "security/policies/**",
  "security/gitleaks/**",
  "security/semgrep/**",
  "security/trivy/**",
  "scripts/gates/**",
  "scripts/release-readiness.ts",
  "scripts/security-release-gate.ts",
  "scripts/check-coverage-regression.ts",
  "scripts/check-flake-rate.ts",
  "scripts/run-performance.sh",
  "scripts/run-dependency-audit.sh",
  "scripts/generate-sbom.sh",
  "scripts/scan-container.sh",
  "scripts/security/**",
  "scripts/hooks/**",
  "tests/gates/**",
  // Quarantine and sharding rules; their JSON data changes routinely.
  "tests/testops/*.py",
  "tests/chaos/run-scenarios.sh",
  "tests/performance/k6/**",
  ".pre-commit-config.yaml",
  "Makefile",
  // Scanners pick these up by name, so adding one can switch a scan off.
  // None exists today; `check` reports a new one as added.
  "**/.gitleaks.toml",
  "**/.gitleaksignore",
  "**/.semgrepignore",
  "**/.trivyignore",
  "**/.trivyignore.yaml",
  "**/.hadolint.yaml",
  "**/.hadolint.yml",
  "**/.checkov.yaml",
  "**/.checkov.yml",
];

/** Only these parts of a file are frozen (the rest changes routinely). */
export const PARTIAL: Record<string, string> = {
  // Dependency bumps must not need a freeze update; the gate commands must.
  "package.json": "scripts",
};

export type Snapshot = {
  areas: Record<string, { tier: string; evidence: string[] }>;
  tier_policy: Record<string, Record<string, string | boolean>>;
  release_thresholds: Record<string, number>;
  max_waiver_days: number | null;
  runtime_paths: string[];
  gate_paths: string[];
  waivers: number;
  required_checks: string[];
  ruleset_rules: string[];
  workflow_jobs: Record<string, string[]>;
  continue_on_error: Record<string, number>;
};

export type Approval = { date: string; reason: string; weakenings: string[] };

export type Baseline = {
  version: 1;
  files: Record<string, string>;
  snapshot: Snapshot;
  approvals: Approval[];
};

// ---------------------------------------------------------------------------
// Reading the tree
// ---------------------------------------------------------------------------

/** Tracked and untracked (not ignored) files, so a new gate file is seen locally too. */
export function listFiles(root: string): string[] {
  const out = execFileSync(
    "git",
    ["ls-files", "--cached", "--others", "--exclude-standard"],
    { cwd: root, encoding: "utf8" },
  );
  return [...new Set(out.split("\n").filter(Boolean))].sort();
}

export function protectedFiles(files: string[]): string[] {
  return files.filter(
    (file) =>
      file !== BASELINE_PATH &&
      (matchesAny(file, PROTECTED) || file in PARTIAL),
  );
}

const sha256 = (data: string | Buffer) =>
  createHash("sha256").update(data).digest("hex");

export function hashFiles(
  root: string,
  files: string[],
): Record<string, string> {
  const hashes: Record<string, string> = {};
  for (const file of protectedFiles(files)) {
    const path = join(root, file);
    if (!existsSync(path)) continue;
    const key = PARTIAL[file];
    if (key) {
      const value = (
        JSON.parse(readFileSync(path, "utf8")) as Record<string, unknown>
      )[key];
      hashes[`${file}#${key}`] = sha256(JSON.stringify(value ?? null));
    } else {
      hashes[file] = sha256(readFileSync(path));
    }
  }
  return hashes;
}

// ---------------------------------------------------------------------------
// Snapshot: what the gates enforce
// ---------------------------------------------------------------------------

type Obj = Record<string, unknown>;
const obj = (value: unknown): Obj =>
  value && typeof value === "object" && !Array.isArray(value)
    ? (value as Obj)
    : {};
const list = (value: unknown): unknown[] => (Array.isArray(value) ? value : []);
const strings = (value: unknown): string[] => list(value).map(String);

function readYaml(root: string, path: string): Obj {
  const full = join(root, path);
  return existsSync(full) ? obj(parse(readFileSync(full, "utf8"))) : {};
}

function evidenceKeys(entry: Obj): string[] {
  const kind = String(entry.kind);
  const base = `${kind} ${String(entry.report ?? entry.check ?? "")}`.trim();
  const keys = [base];
  for (const test of strings(entry.tests)) keys.push(`${base} :: test ${test}`);
  for (const spec of strings(entry.specs)) keys.push(`${base} :: spec ${spec}`);
  for (const project of strings(entry.projects))
    keys.push(`${base} :: project ${project}`);
  return keys;
}

export function snapshot(root: string, files: string[]): Snapshot {
  const risk = readYaml(root, "security/policies/risk-model.yml");
  const tierOf = new Map<string, string>();
  for (const [tier, entry] of Object.entries(obj(risk.risk_tiers))) {
    for (const area of strings(obj(entry).areas)) tierOf.set(area, tier);
  }
  const areas: Snapshot["areas"] = {};
  for (const [name, raw] of Object.entries(obj(risk.areas))) {
    areas[name] = {
      tier: tierOf.get(name) ?? "none",
      evidence: list(obj(raw).evidence)
        .flatMap((e) => evidenceKeys(obj(e)))
        .sort(),
    };
  }
  const tierPolicy: Snapshot["tier_policy"] = {};
  for (const [tier, rule] of Object.entries(obj(risk.tier_policy))) {
    tierPolicy[tier] = obj(rule) as Record<string, string | boolean>;
  }
  const mergeGate = obj(risk.merge_gate);

  const waivers = list(
    readYaml(root, "security/policies/waivers.yml").waivers,
  ).length;

  const rulesetPath = join(root, ".github/rulesets/main.json");
  const ruleset = existsSync(rulesetPath)
    ? obj(JSON.parse(readFileSync(rulesetPath, "utf8")))
    : {};
  const rules = list(ruleset.rules).map(obj);
  const requiredChecks = rules
    .filter((rule) => rule.type === "required_status_checks")
    .flatMap((rule) => list(obj(rule.parameters).required_status_checks))
    .map((check) => String(obj(check).context))
    .sort();

  const workflowJobs: Snapshot["workflow_jobs"] = {};
  const continueOnError: Snapshot["continue_on_error"] = {};
  for (const file of files.filter((f) =>
    /^\.github\/workflows\/[^/]+\.ya?ml$/.test(f),
  )) {
    if (!existsSync(join(root, file))) continue;
    const workflow = readYaml(root, file);
    const jobs = Object.entries(obj(workflow.jobs));
    workflowJobs[file] = jobs
      .map(([id, job]) => String(obj(job).name ?? id))
      .sort();
    let count = 0;
    for (const [, job] of jobs) {
      if (obj(job)["continue-on-error"] === true) count += 1;
      for (const step of list(obj(job).steps)) {
        if (obj(step)["continue-on-error"] === true) count += 1;
      }
    }
    continueOnError[file] = count;
  }

  return {
    areas,
    tier_policy: tierPolicy,
    release_thresholds: obj(risk.release_thresholds) as Record<string, number>,
    max_waiver_days:
      typeof mergeGate.max_waiver_days === "number"
        ? mergeGate.max_waiver_days
        : null,
    runtime_paths: strings(mergeGate.runtime_paths).sort(),
    gate_paths: strings(mergeGate.gate_paths).sort(),
    waivers,
    required_checks: requiredChecks,
    ruleset_rules: rules.map((rule) => String(rule.type)).sort(),
    workflow_jobs: workflowJobs,
    continue_on_error: continueOnError,
  };
}

// ---------------------------------------------------------------------------
// Comparing
// ---------------------------------------------------------------------------

const TIER_RANK: Record<string, number> = { P0: 0, P1: 1, P2: 2, none: 3 };
const ACTION_RANK: Record<string, number> = { block: 0, warn: 1, ignore: 2 };
const missing = (before: string[], after: string[]) =>
  before.filter((item) => !after.includes(item));

/** Every way `after` enforces less than `before`. Empty means no weakening. */
export function weakenings(before: Snapshot, after: Snapshot): string[] {
  const found: string[] = [];

  for (const [name, area] of Object.entries(before.areas)) {
    const now = after.areas[name];
    if (!now) {
      found.push(`risk area ${name} was removed`);
      continue;
    }
    if ((TIER_RANK[now.tier] ?? 3) > (TIER_RANK[area.tier] ?? 3)) {
      found.push(`risk area ${name} moved from ${area.tier} to ${now.tier}`);
    }
    for (const key of missing(area.evidence, now.evidence)) {
      found.push(`risk area ${name} lost evidence: ${key}`);
    }
  }

  for (const [tier, rule] of Object.entries(before.tier_policy)) {
    const now = after.tier_policy[tier] ?? {};
    for (const field of ["on_fail", "on_missing"]) {
      const was = ACTION_RANK[String(rule[field])] ?? 0;
      const is = ACTION_RANK[String(now[field])] ?? 2;
      if (is > was)
        found.push(
          `tier_policy.${tier}.${field} loosened from ${rule[field]} to ${now[field]}`,
        );
    }
    if (rule.waivable === false && now.waivable !== false) {
      found.push(`tier_policy.${tier} became waivable`);
    }
  }

  for (const [key, was] of Object.entries(before.release_thresholds)) {
    const is = after.release_thresholds[key];
    if (typeof is !== "number") {
      found.push(`release threshold ${key} was removed`);
    } else if (key.startsWith("min_") || key.endsWith("_pass_rate_percent")) {
      if (is < was)
        found.push(`release threshold ${key} lowered from ${was} to ${is}`);
    } else if (is > was) {
      // max_* limits and secrets_allowed: higher is looser.
      found.push(`release threshold ${key} raised from ${was} to ${is}`);
    }
  }

  if (
    before.max_waiver_days !== null &&
    (after.max_waiver_days === null ||
      after.max_waiver_days > before.max_waiver_days)
  ) {
    found.push(
      `merge_gate.max_waiver_days raised from ${before.max_waiver_days} to ${after.max_waiver_days}`,
    );
  }
  for (const path of missing(before.runtime_paths, after.runtime_paths)) {
    found.push(`merge_gate.runtime_paths lost ${path}`);
  }
  for (const path of missing(before.gate_paths, after.gate_paths)) {
    found.push(`merge_gate.gate_paths lost ${path}`);
  }
  if (after.waivers > before.waivers) {
    found.push(
      `waivers.yml grew from ${before.waivers} to ${after.waivers} waiver(s)`,
    );
  }
  for (const check of missing(before.required_checks, after.required_checks)) {
    found.push(`required status check "${check}" was removed from the ruleset`);
  }
  for (const rule of missing(before.ruleset_rules, after.ruleset_rules)) {
    found.push(`ruleset rule ${rule} was removed`);
  }
  for (const [file, jobs] of Object.entries(before.workflow_jobs)) {
    const now = after.workflow_jobs[file];
    if (!now) {
      found.push(`workflow ${file} was removed`);
      continue;
    }
    for (const job of missing(jobs, now))
      found.push(`workflow ${file} lost job "${job}"`);
  }
  for (const [file, count] of Object.entries(after.continue_on_error)) {
    const was = before.continue_on_error[file] ?? 0;
    if (count > was) {
      found.push(
        `workflow ${file} has ${count - was} more continue-on-error step(s)`,
      );
    }
  }
  return found;
}

export type FileDrift = {
  changed: string[];
  added: string[];
  removed: string[];
};

export function fileDrift(
  baseline: Record<string, string>,
  current: Record<string, string>,
): FileDrift {
  const changed: string[] = [];
  const added: string[] = [];
  for (const [file, hash] of Object.entries(current)) {
    if (!(file in baseline)) added.push(file);
    else if (baseline[file] !== hash) changed.push(file);
  }
  const removed = Object.keys(baseline).filter((file) => !(file in current));
  return {
    changed: changed.sort(),
    added: added.sort(),
    removed: removed.sort(),
  };
}

export function loadBaseline(root: string): Baseline | null {
  const path = join(root, BASELINE_PATH);
  return existsSync(path)
    ? (JSON.parse(readFileSync(path, "utf8")) as Baseline)
    : null;
}

export function buildBaseline(root: string, approvals: Approval[]): Baseline {
  const files = listFiles(root);
  return {
    version: 1,
    files: hashFiles(root, files),
    snapshot: snapshot(root, files),
    approvals,
  };
}
