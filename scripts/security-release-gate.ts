import { existsSync, readFileSync } from "node:fs";
import { loadReleaseThresholds } from "./gates/lib/tier-policy.ts";

// Limits come from security/policies/risk-model.yml (release_thresholds);
// the fallbacks keep the historical zero-tolerance values if it is absent.
const policy = loadReleaseThresholds() ?? {};
const maxCriticalDependencyVulns = policy.max_critical_dependency_vulns ?? 0;
const maxCriticalContainerVulns = policy.max_critical_container_vulns ?? 0;

type GateResult = {
  name: string;
  passed: boolean;
  reason?: string;
};

const gates: GateResult[] = [
  requireFile("secrets", "reports/gitleaks.sarif"),
  requireFile("sast", "reports/semgrep.sarif"),
  requireFile("sca", "reports/trivy-fs.json"),
  requireFile("containers", "reports/trivy-images.json"),
  requireFile("sbom-cyclonedx", "security/sbom/securedox-source.cdx.json"),
  requireFile("sbom-spdx", "security/sbom/securedox-source.spdx.json"),
];

if (existsSync("reports/trivy-fs.json")) {
  gates.push(
    assertNoCriticalTrivyFindings(
      "trivy-fs-critical",
      "reports/trivy-fs.json",
      maxCriticalDependencyVulns,
    ),
  );
}
if (existsSync("reports/trivy-images.json")) {
  gates.push(
    assertNoCriticalTrivyFindings(
      "trivy-images-critical",
      "reports/trivy-images.json",
      maxCriticalContainerVulns,
    ),
  );
}

for (const gate of gates) {
  const prefix = gate.passed ? "PASS" : "FAIL";
  console.log(
    `${prefix} ${gate.name}${gate.reason ? ` - ${gate.reason}` : ""}`,
  );
}

if (gates.some((gate) => !gate.passed)) {
  process.exit(1);
}

function requireFile(name: string, path: string): GateResult {
  if (!existsSync(path)) {
    return { name, passed: false, reason: `${path} is missing` };
  }
  if (readFileSync(path, "utf8").trim().length === 0) {
    return { name, passed: false, reason: `${path} is empty` };
  }
  return { name, passed: true };
}

function assertNoCriticalTrivyFindings(
  name: string,
  path: string,
  maxAllowed: number,
): GateResult {
  const report = JSON.parse(readFileSync(path, "utf8")) as {
    Results?: Array<{ Target?: string; Vulnerabilities?: Array<{ Severity?: string; VulnerabilityID?: string; PkgName?: string; InstalledVersion?: string; FixedVersion?: string }> }>;
  };
  const findings = report.Results?.flatMap((result) =>
    (result.Vulnerabilities ?? [])
      .filter((finding) => finding.Severity === "CRITICAL")
      .map((finding) => ({ ...finding, target: result.Target ?? "unknown target" })),
  ) ?? [];
  if (findings.length > maxAllowed) {
    return {
      name,
      passed: false,
      reason: `${findings.length} critical findings: ${findings.slice(0, 20).map((finding) =>
        `${finding.VulnerabilityID ?? "unknown ID"} ${finding.PkgName ?? "unknown package"} ${finding.InstalledVersion ?? "?"} -> ${finding.FixedVersion || "no listed fix"} [${finding.target}]`,
      ).join("; ")}${findings.length > 20 ? "; see full report for remaining findings" : ""}`,
    };
  }
  return { name, passed: true };
}
