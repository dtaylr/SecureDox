// Judges the scanner reports against security/policies/release-security-policy.yml.
// It reads the findings, not only that a report exists: a report that is
// missing, empty, unreadable or covers nothing fails.

import { existsSync, readFileSync } from "node:fs";
import { parse } from "yaml";
import { countSarifFindings } from "./gates/lib/scan-reports.ts";
import type { Sarif } from "./gates/lib/scan-reports.ts";
import { loadReleaseThresholds } from "./gates/lib/tier-policy.ts";

type Severities = { report: string; fail_on_severity: string[] };
type Policy = {
  required_gates: {
    secrets: { report: string };
    sast: Severities;
    sca: Severities;
    containers: Severities;
    sbom: { required_files: string[] };
  };
};
type TrivyReport = {
  Results?: Array<{
    Target?: string;
    Vulnerabilities?: Array<{
      Severity?: string;
      VulnerabilityID?: string;
      PkgName?: string;
      InstalledVersion?: string;
      FixedVersion?: string;
    }>;
  }>;
};
type Sbom = { components?: unknown[]; packages?: unknown[] };

// No fallback: without the policy there is nothing to judge against.
const { required_gates: required } = parse(
  readFileSync("security/policies/release-security-policy.yml", "utf8"),
) as Policy;
// Limits come from security/policies/risk-model.yml (release_thresholds);
// the fallbacks keep the historical zero-tolerance values if it is absent.
const thresholds = loadReleaseThresholds() ?? {};

let failed = false;
gate("secrets", () => checkSarif(required.secrets.report));
gate("sast", () =>
  checkSarif(required.sast.report, required.sast.fail_on_severity),
);
gate("sca", () =>
  checkTrivy(required.sca, thresholds.max_critical_dependency_vulns ?? 0),
);
gate("containers", () =>
  checkTrivy(required.containers, thresholds.max_critical_container_vulns ?? 0),
);
for (const path of required.sbom.required_files) {
  gate("sbom", () => {
    const sbom = readReport<Sbom>(path);
    // CycloneDX lists components, SPDX lists packages.
    if (!(sbom.components ?? sbom.packages)?.length) {
      throw new Error(`${path} lists nothing`);
    }
  });
}
if (failed) process.exit(1);

/** Runs one check and prints its result; the check throws the reason to fail. */
function gate(name: string, check: () => void) {
  try {
    check();
    console.log(`PASS ${name}`);
  } catch (error) {
    failed = true;
    console.log(
      `FAIL ${name} - ${error instanceof Error ? error.message : String(error)}`,
    );
  }
}

function readReport<T>(path: string): T {
  if (!existsSync(path)) throw new Error(`${path} is missing`);
  const text = readFileSync(path, "utf8").trim();
  if (!text) throw new Error(`${path} is empty`);
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new Error(`${path} is not valid JSON`);
  }
}

function checkSarif(path: string, severities?: string[]) {
  const report = readReport<Sarif>(path);
  if (!report.runs?.length) throw new Error(`${path} contains no scan`);
  const count = countSarifFindings(
    report,
    severities?.map((severity) => severity.toLowerCase()),
  );
  if (count > 0) throw new Error(`${count} finding(s) in ${path}`);
}

function checkTrivy({ report, fail_on_severity }: Severities, max: number) {
  const results = readReport<TrivyReport>(report).Results;
  if (!results?.length) throw new Error(`${report} scanned nothing`);
  const findings = results.flatMap((result) =>
    (result.Vulnerabilities ?? [])
      .filter((finding) => fail_on_severity.includes(finding.Severity ?? ""))
      .map(
        (finding) =>
          `${finding.VulnerabilityID ?? "unknown ID"} ${finding.PkgName ?? "unknown package"} ${finding.InstalledVersion ?? "?"} -> ${finding.FixedVersion || "no listed fix"} [${result.Target ?? "unknown target"}]`,
      ),
  );
  if (findings.length > max) {
    throw new Error(
      `${findings.length} ${fail_on_severity.join("/")} finding(s): ${findings.slice(0, 20).join("; ")}${findings.length > 20 ? "; see full report for remaining findings" : ""}`,
    );
  }
}
