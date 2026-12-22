// Gate freeze CLI. See scripts/gates/lib/freeze.ts for what is frozen and why.
//
//   check    Fail if any protected gate/CI file differs from the baseline in
//            security/policies/gate-freeze.json. Run by the merge gate's plan
//            job and by quality-checks on main.
//   update   Regenerate the baseline after an explicitly approved gate change.
//            Refuses if the change weakens a gate, unless
//              --allow-weakening "<who approved it and why>"
//            which is recorded in the baseline's approvals list.
//
// Options: --root <dir> (default .). Environment: GATE_TODAY=YYYY-MM-DD.

import { writeFileSync } from "node:fs";
import { join } from "node:path";
import {
  BASELINE_PATH,
  buildBaseline,
  fileDrift,
  loadBaseline,
  weakenings,
} from "./lib/freeze.ts";

const [command, ...rest] = process.argv.slice(2);
const option = (name: string): string | undefined => {
  const index = rest.indexOf(`--${name}`);
  return index === -1 ? undefined : rest[index + 1];
};
const root = option("root") ?? ".";

try {
  if (command === "check") process.exit(check());
  if (command === "update") process.exit(await update());
  console.error(
    'usage: freeze.ts check|update [--root <dir>] [--allow-weakening "<reason>"]',
  );
  process.exit(2);
} catch (error) {
  // An unreadable baseline or policy fails closed.
  console.error(
    `gate freeze error: ${error instanceof Error ? error.message : String(error)}`,
  );
  process.exit(1);
}

function check(): number {
  const baseline = loadBaseline(root);
  if (!baseline) {
    console.error(
      `gate freeze: ${BASELINE_PATH} is missing; the gates cannot be verified.`,
    );
    return 1;
  }
  const current = buildBaseline(root, baseline.approvals);
  const drift = fileDrift(baseline.files, current.files);
  const weaker = weakenings(baseline.snapshot, current.snapshot);
  const total =
    drift.changed.length + drift.added.length + drift.removed.length;

  if (total === 0 && weaker.length === 0) {
    console.log(
      `gate freeze: ${Object.keys(current.files).length} protected files match the baseline.`,
    );
    return 0;
  }

  const lines = ["gate freeze: frozen gate/CI files differ from the baseline."];
  for (const file of drift.changed) lines.push(`  changed  ${file}`);
  for (const file of drift.added) lines.push(`  added    ${file}`);
  for (const file of drift.removed) lines.push(`  removed  ${file}`);
  if (weaker.length > 0) {
    lines.push("", "These changes weaken a gate:");
    for (const item of weaker) lines.push(`  - ${item}`);
  }
  lines.push(
    "",
    "The gates are frozen: change them only when explicitly asked to.",
    "If this change was approved, run `yarn gate:freeze update` (plus",
    '--allow-weakening "<who approved it and why>" for a weakening) and commit',
    `${BASELINE_PATH} with the change, so the approval is visible in review.`,
  );
  console.error(lines.join("\n"));
  if (process.env.GITHUB_ACTIONS) {
    console.log(
      `::error title=Gate freeze::${total} frozen gate file(s) changed without a baseline update`,
    );
  }
  return 1;
}

async function update(): Promise<number> {
  const previous = loadBaseline(root);
  const approvals = previous?.approvals ?? [];
  const next = buildBaseline(root, approvals);

  if (previous) {
    const weaker = weakenings(previous.snapshot, next.snapshot);
    for (const file of fileDrift(previous.files, next.files).removed) {
      weaker.push(`protected file ${file} was removed`);
    }
    if (weaker.length > 0) {
      const reason = option("allow-weakening");
      if (!reason) {
        console.error(
          [
            "gate freeze: refusing to record a weaker gate:",
            ...weaker.map((w) => `  - ${w}`),
            "",
            'Re-run with --allow-weakening "<who approved it and why>" if this was approved.',
          ].join("\n"),
        );
        return 1;
      }
      next.approvals = [
        ...approvals,
        {
          date: process.env.GATE_TODAY ?? new Date().toISOString().slice(0, 10),
          reason,
          weakenings: weaker,
        },
      ];
    }
  }

  // Written in the repo's Prettier style, so the pre-commit prettier hook
  // leaves the file alone and its bytes stay what `update` produced.
  const target = join(root, BASELINE_PATH);
  const prettier = await import("prettier");
  const style = (await prettier.resolveConfig(target)) ?? {};
  writeFileSync(
    target,
    await prettier.format(JSON.stringify(next, null, 2), {
      ...style,
      filepath: target,
    }),
  );
  console.log(
    `gate freeze: baseline written with ${Object.keys(next.files).length} protected files.`,
  );
  return 0;
}
