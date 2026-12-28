// Reads scanner reports for the security gate and the release scorecard, so
// both count findings the same way.

export type Sarif = {
  runs?: Array<{
    tool?: {
      driver?: {
        rules?: Array<{
          id?: string;
          defaultConfiguration?: { level?: string };
        }>;
      };
    };
    results?: Array<{
      ruleId?: string;
      level?: string;
      suppressions?: unknown[];
    }>;
  }>;
};

/**
 * Findings in a SARIF report, optionally only those at the given levels.
 *
 * A finding without a level takes it from its rule, and a rule without one is
 * a warning (SARIF 2.1.0, 3.27.10). Semgrep always relies on this, so reading
 * the finding alone counts none of its errors. Findings suppressed in the
 * source (nosemgrep) are listed in the report but do not count.
 */
export function countSarifFindings(sarif: Sarif, levels?: string[]): number {
  let count = 0;
  for (const run of sarif.runs ?? []) {
    const ruleLevels = new Map(
      (run.tool?.driver?.rules ?? []).map((rule) => [
        rule.id,
        rule.defaultConfiguration?.level,
      ]),
    );
    for (const result of run.results ?? []) {
      if (result.suppressions?.length) continue;
      const level = result.level ?? ruleLevels.get(result.ruleId) ?? "warning";
      if (!levels || levels.includes(level.toLowerCase())) count += 1;
    }
  }
  return count;
}
