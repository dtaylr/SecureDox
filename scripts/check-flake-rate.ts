import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";

// Flake rate of the e2e suite: tests that failed and then passed on a retry
// (Playwright's "flaky" status), as a share of the tests that executed.
//
// This only measures something when the run allowed retries. The release
// lane sets PLAYWRIGHT_RETRIES=1 for this; with retries off, no test can be
// flaky and the rate is a meaningless 0%, so the summary records
// "retries_enabled": false.
//
// With no Playwright report there is nothing to measure: the script writes
// no summary and exits 1, so the release scorecard reports the flake rate as
// missing instead of reading a made-up 0%.
const output = "reports/flake-summary.json";
const source = "tests/reports/playwright-results.json";

const report = existsSync(source)
  ? JSON.parse(readFileSync(source, "utf8"))
  : null;
if (!report?.stats) {
  console.error(`no Playwright report at ${source}; flake rate not measured`);
  process.exit(1);
}

const flaky = report.stats.flaky ?? 0;
const executed =
  (report.stats.expected ?? 0) + (report.stats.unexpected ?? 0) + flaky;
const retries = countRetries(report);
const retriesEnabled = (report.config?.projects ?? []).some(
  (project: { retries?: number }) => (project.retries ?? 0) > 0,
);
const flakeRate = executed === 0 ? 0 : (flaky / executed) * 100;

mkdirSync("reports", { recursive: true });
writeFileSync(
  output,
  `${JSON.stringify(
    {
      flake_rate: `${flakeRate.toFixed(1)}%`,
      flaky,
      executed,
      retries,
      retries_enabled: retriesEnabled,
    },
    null,
    2,
  )}\n`,
);
console.log(
  `flake_rate=${flakeRate.toFixed(1)}% flaky=${flaky} executed=${executed} retries_enabled=${retriesEnabled}`,
);

function countRetries(node: unknown): number {
  if (!node || typeof node !== "object") {
    return 0;
  }
  if (Array.isArray(node)) {
    return node.reduce((total, item) => total + countRetries(item), 0);
  }
  const object = node as Record<string, unknown>;
  const ownRetries = Array.isArray(object.results)
    ? object.results.filter((result) => {
        const value = result as { retry?: number };
        return (value.retry ?? 0) > 0;
      }).length
    : 0;
  return (
    ownRetries +
    Object.values(object).reduce<number>(
      (total, value) => total + countRetries(value),
      0,
    )
  );
}
