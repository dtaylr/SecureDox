// Tier gate CLI. Reads security/policies/risk-model.yml and waivers.yml.
//
//   plan      Work out which risk areas a change touches and whether the
//             running stack is needed to produce their evidence.
//               --base <sha> --head <sha>   (or --files a,b,c)
//               --output reports/merge-gate-plan.json
//             Writes needs_stack=true|false, needs_scale=true|false (the scale
//             profile is needed too), applicable_areas=a,b,c and
//             reports=r1,r2 (the reports those areas read, so the workflow
//             runs only the suites that write them) to $GITHUB_OUTPUT.
//
//   evaluate  Read the evidence for every applicable area and decide.
//               --plan reports/merge-gate-plan.json   areas from a plan
//               --all                                 every area (release lane)
//               --base/--head or --files              areas from a diff
//               --root .                              where evidence lives
//               --output reports/merge-gate.json
//               --no-fail                             report only
//             Exits 1 on BLOCK unless --no-fail. Appends a Markdown summary
//             to $GITHUB_STEP_SUMMARY when set.
//
// Environment: GATE_TODAY=YYYY-MM-DD overrides the date used for waiver expiry.

import { execFileSync } from "node:child_process";
import {
  appendFileSync,
  mkdirSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import { dirname } from "node:path";
import {
  applicableAreas,
  evaluateGate,
  loadRiskPolicy,
  loadWaivers,
  needsScale,
  needsStack,
  neededReports,
  renderMarkdown,
  validateWaivers,
} from "./lib/tier-policy.ts";
import type { RiskPolicy } from "./lib/tier-policy.ts";

type Plan = {
  mode: "pr" | "release";
  base: string | null;
  head: string | null;
  changed_files: string[] | null;
  applicable: Record<string, string[]>;
  needs_stack: boolean;
  needs_scale: boolean;
  reports: string[];
};

const [command, ...rest] = process.argv.slice(2);
const args = parseArgs(rest);
const policyPath = stringArg("policy") ?? "security/policies/risk-model.yml";
const waiversPath = stringArg("waivers") ?? "security/policies/waivers.yml";

try {
  const policy = loadRiskPolicy(policyPath);
  if (command === "plan") {
    runPlan(policy);
  } else if (command === "evaluate") {
    runEvaluate(policy);
  } else {
    console.error(
      "usage: tier-gate.ts plan|evaluate [options]  (see the header of this file)",
    );
    process.exit(2);
  }
} catch (error) {
  // A policy or waiver file the gate cannot read is a failure, never a pass.
  console.error(
    `tier gate error: ${error instanceof Error ? error.message : String(error)}`,
  );
  process.exit(1);
}

function runPlan(policy: RiskPolicy): void {
  const plan = buildPlan(policy);
  const output = stringArg("output") ?? "reports/merge-gate-plan.json";
  writeJson(output, plan);
  const areas = Object.keys(plan.applicable);
  if (process.env.GITHUB_OUTPUT) {
    // reports is the test selection: merge-gate.yml runs a suite only when
    // an applicable area reads the report that suite writes.
    appendFileSync(
      process.env.GITHUB_OUTPUT,
      `needs_stack=${plan.needs_stack}\nneeds_scale=${plan.needs_scale}\n` +
        `applicable_areas=${areas.join(",")}\n` +
        `reports=${plan.reports.join(",")}\n`,
    );
  }
  console.log(
    `changed files: ${plan.changed_files === null ? "unknown (fail closed)" : plan.changed_files.length}\n` +
      `applicable areas: ${areas.length > 0 ? areas.join(", ") : "none"}\n` +
      `needs stack: ${plan.needs_stack}\n` +
      `needs scale: ${plan.needs_scale}\n` +
      `reports: ${plan.reports.length > 0 ? plan.reports.join(", ") : "none"}`,
  );
}

function runEvaluate(policy: RiskPolicy): void {
  const planPath = stringArg("plan");
  const plan: Plan = planPath
    ? (JSON.parse(readFileSync(planPath, "utf8")) as Plan)
    : buildPlan(policy);
  const applicable = new Map(Object.entries(plan.applicable));
  const today = process.env.GATE_TODAY ?? new Date().toISOString().slice(0, 10);
  const { valid, problems } = validateWaivers(
    loadWaivers(waiversPath),
    policy,
    today,
  );

  const report = evaluateGate({
    policy,
    applicable,
    root: stringArg("root") ?? ".",
    waivers: valid,
    waiverProblems: problems,
    mode: plan.mode,
    changedFiles: plan.changed_files?.length ?? 0,
  });
  if (plan.changed_files === null && plan.mode === "pr") {
    report.warnings.unshift(
      "Changed files could not be computed, so every area was evaluated (fail closed).",
    );
  }

  const output = stringArg("output") ?? "reports/merge-gate.json";
  writeJson(output, report);
  const markdown = renderMarkdown(report);
  writeFileSync(output.replace(/\.json$/, ".md"), markdown);
  if (process.env.GITHUB_STEP_SUMMARY)
    appendFileSync(process.env.GITHUB_STEP_SUMMARY, markdown);
  console.log(markdown);

  if (report.decision === "BLOCK" && !args["no-fail"]) process.exit(1);
}

function buildPlan(policy: RiskPolicy): Plan {
  if (args.all) {
    const applicable = applicableAreas(policy, [], { all: true });
    return {
      mode: "release",
      base: null,
      head: null,
      changed_files: null,
      applicable: Object.fromEntries(applicable),
      needs_stack: needsStack(policy, applicable),
      needs_scale: needsScale(policy, applicable),
      reports: neededReports(policy, applicable),
    };
  }
  const base = stringArg("base");
  const head = stringArg("head");
  const files = stringArg("files");
  const changed =
    files !== null
      ? splitList(files)
      : base && head
        ? gitChangedFiles(base, head)
        : null;
  const applicable = applicableAreas(policy, changed);
  return {
    mode: "pr",
    base,
    head,
    changed_files: changed,
    applicable: Object.fromEntries(applicable),
    needs_stack: needsStack(policy, applicable),
    needs_scale: needsScale(policy, applicable),
    reports: neededReports(policy, applicable),
  };
}

function gitChangedFiles(base: string, head: string): string[] | null {
  try {
    // Three dots: changes on head since it branched from base. --no-renames
    // lists both sides of a rename, so moving a file out of a P0 path still
    // counts as touching that path.
    const output = execFileSync(
      "git",
      ["diff", "--name-only", "--no-renames", `${base}...${head}`],
      {
        encoding: "utf8",
        stdio: ["ignore", "pipe", "pipe"],
      },
    );
    return splitList(output);
  } catch (error) {
    console.error(
      `git diff ${base}...${head} failed; evaluating every area. ${String(error)}`,
    );
    return null;
  }
}

function splitList(raw: string): string[] {
  return raw
    .split(/[\n,]/)
    .map((item) => item.trim())
    .filter(Boolean)
    .sort();
}

function writeJson(path: string, value: unknown): void {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, `${JSON.stringify(value, null, 2)}\n`);
}

function parseArgs(argv: string[]): Record<string, string | boolean> {
  const parsed: Record<string, string | boolean> = {};
  for (let i = 0; i < argv.length; i += 1) {
    const item = argv[i] ?? "";
    if (!item.startsWith("--")) continue;
    const next = argv[i + 1];
    if (next === undefined || next.startsWith("--")) {
      parsed[item.slice(2)] = true;
    } else {
      parsed[item.slice(2)] = next;
      i += 1;
    }
  }
  return parsed;
}

function stringArg(name: string): string | null {
  const value = args[name];
  return typeof value === "string" ? value : null;
}
