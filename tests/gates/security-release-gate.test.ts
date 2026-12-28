// Cases for the security release gate (scripts/security-release-gate.ts): it
// must read what the scanners found, not only that a report exists.
// Run: yarn test:gates

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  copyFileSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { countSarifFindings } from "../../scripts/gates/lib/scan-reports.ts";

const GATE = join(process.cwd(), "scripts/security-release-gate.ts");
const POLICY = "security/policies/release-security-policy.yml";
const RISK_MODEL = "security/policies/risk-model.yml";

// Shaped like Semgrep's output: the level is on the rule, not on the finding.
const sarif = (level?: string, extra: object = {}) => ({
  version: "2.1.0",
  runs: [
    {
      tool: {
        driver: {
          name: "scanner",
          rules: [{ id: "planted", defaultConfiguration: { level } }],
        },
      },
      results: level ? [{ ruleId: "planted", ...extra }] : [],
    },
  ],
});
const trivy = (...severities: string[]) => ({
  SchemaVersion: 2,
  Results: [
    {
      Target: "yarn.lock",
      Vulnerabilities: severities.map((Severity) => ({
        Severity,
        VulnerabilityID: "CVE-0000-0001",
        PkgName: "planted",
      })),
    },
  ],
});

const CLEAN: Record<string, unknown> = {
  "reports/gitleaks.sarif": sarif(),
  "reports/semgrep.sarif": sarif(),
  "reports/trivy-fs.json": trivy(),
  "reports/trivy-images.json": trivy("HIGH"),
  "security/sbom/securedox-source.cdx.json": { components: [{ name: "a" }] },
  "security/sbom/securedox-source.spdx.json": { packages: [{ name: "a" }] },
};

function gate(changes: Record<string, unknown> = {}, policy = true) {
  const dir = mkdtempSync(join(tmpdir(), "security-gate-"));
  try {
    for (const [path, content] of Object.entries({ ...CLEAN, ...changes })) {
      if (content === undefined) continue;
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      writeFileSync(
        join(dir, path),
        typeof content === "string" ? content : JSON.stringify(content),
      );
    }
    mkdirSync(join(dir, "security/policies"), { recursive: true });
    copyFileSync(RISK_MODEL, join(dir, RISK_MODEL));
    if (policy) copyFileSync(POLICY, join(dir, POLICY));
    const result = spawnSync(
      process.execPath,
      ["--experimental-strip-types", "--no-warnings", GATE],
      { cwd: dir, encoding: "utf8" },
    );
    return { status: result.status, output: result.stdout + result.stderr };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

describe("security release gate", () => {
  test("clean reports pass", () => {
    const { status, output } = gate();
    assert.equal(status, 0, output);
  });

  const blocked: [string, Record<string, unknown>, RegExp][] = [
    [
      "a leaked secret",
      { "reports/gitleaks.sarif": sarif("error") },
      /FAIL secrets - 1 finding/,
    ],
    [
      "a SAST error",
      { "reports/semgrep.sarif": sarif("error") },
      /FAIL sast - 1 finding/,
    ],
    [
      "a SAST warning",
      { "reports/semgrep.sarif": sarif("warning") },
      /FAIL sast - 1 finding/,
    ],
    [
      "a critical dependency",
      { "reports/trivy-fs.json": trivy("CRITICAL") },
      /FAIL sca - 1 CRITICAL .*CVE-0000-0001/,
    ],
    [
      "a critical image vulnerability",
      { "reports/trivy-images.json": trivy("CRITICAL") },
      /FAIL containers - 1 CRITICAL/,
    ],
    [
      "a SARIF report without a run",
      { "reports/gitleaks.sarif": {} },
      /FAIL secrets - .*no scan/,
    ],
    [
      "a Trivy report that scanned nothing",
      { "reports/trivy-fs.json": { SchemaVersion: 2, Results: [] } },
      /FAIL sca - .*scanned nothing/,
    ],
    [
      "an SBOM without components",
      { "security/sbom/securedox-source.cdx.json": { components: [] } },
      /FAIL sbom .*cdx.json lists nothing/,
    ],
    [
      "an SBOM without packages",
      { "security/sbom/securedox-source.spdx.json": { packages: [] } },
      /FAIL sbom .*spdx.json lists nothing/,
    ],
    [
      "a missing report",
      { "reports/semgrep.sarif": undefined },
      /FAIL sast - .*missing/,
    ],
    [
      "an empty report",
      { "reports/trivy-images.json": "" },
      /FAIL containers - .*empty/,
    ],
    [
      "an unreadable report",
      { "reports/gitleaks.sarif": "{" },
      /FAIL secrets - .*not valid JSON/,
    ],
  ];
  for (const [name, changes, message] of blocked) {
    test(`${name} blocks`, () => {
      const { status, output } = gate(changes);
      assert.equal(status, 1, output);
      assert.match(output, message);
    });
  }

  test("a missing policy blocks", () => {
    assert.notEqual(gate({}, false).status, 0);
  });

  test("a finding suppressed in the source, or below the policy level, passes", () => {
    const suppressed = sarif("error", { suppressions: [{ kind: "inSource" }] });
    assert.equal(gate({ "reports/semgrep.sarif": suppressed }).status, 0);
    assert.equal(gate({ "reports/semgrep.sarif": sarif("note") }).status, 0);
  });
});

describe("SARIF levels", () => {
  test("a finding's own level wins, then its rule's, then warning", () => {
    assert.equal(countSarifFindings(sarif("error"), ["error"]), 1);
    assert.equal(
      countSarifFindings(sarif("error", { level: "note" }), ["error"]),
      0,
    );
    assert.equal(
      countSarifFindings({ runs: [{ results: [{}] }] }, ["warning"]),
      1,
    );
  });
});
