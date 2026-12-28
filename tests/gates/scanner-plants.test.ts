// Plants something each scanner must catch and runs the real `make` target
// against it, in a throwaway repository with this repository's Makefile and
// scanner config. A scanner that is misconfigured into finding nothing fails
// here instead of passing every pull request.
//
// Needs gitleaks, semgrep and trivy on PATH and network access, so it runs in
// the static security job, not in yarn test:gates. A missing scanner fails.
// Run: yarn test:scanners   (PY=<python with certifi> if .venv is not set up)

import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { randomInt } from "node:crypto";
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { after, describe, test } from "node:test";

const ROOT = process.cwd();
const PYTHON = resolve(process.env.PY ?? ".venv/bin/python");
const dirs: string[] = [];
after(() => {
  for (const dir of dirs) rmSync(dir, { recursive: true, force: true });
});

function git(dir: string, ...args: string[]) {
  const identity = ["user.name=t", "user.email=t@example.invalid"];
  const config = [...identity, "commit.gpgsign=false"].flatMap((c) => [
    "-c",
    c,
  ]);
  execFileSync("git", [...config, ...args], { cwd: dir, stdio: "pipe" });
}

function commit(dir: string, files: Record<string, string>) {
  for (const [path, content] of Object.entries(files)) {
    mkdirSync(dirname(join(dir, path)), { recursive: true });
    writeFileSync(join(dir, path), content);
  }
  git(dir, "add", "-A");
  git(dir, "commit", "-qm", "change");
}

function repo(files: Record<string, string>): string {
  const dir = mkdtempSync(join(tmpdir(), "scanner-plants-"));
  dirs.push(dir);
  cpSync(join(ROOT, "Makefile"), join(dir, "Makefile"));
  for (const name of ["gitleaks", "semgrep", "trivy"]) {
    cpSync(join(ROOT, "security", name), join(dir, "security", name), {
      recursive: true,
    });
  }
  git(dir, "init", "-q");
  commit(dir, { ".gitignore": "reports/\n", ...files });
  return dir;
}

function make(dir: string, target: string, report: string) {
  return new Promise<{ status: number | null; log: string; report: string }>(
    (done, fail) => {
      const child = spawn("make", [target, `PY=${PYTHON}`], { cwd: dir });
      let log = "";
      child.stdout.on("data", (data) => (log += data));
      child.stderr.on("data", (data) => (log += data));
      child.on("error", fail);
      child.on("close", (status) => {
        const path = join(dir, report);
        done({
          status,
          log,
          report: existsSync(path) ? readFileSync(path, "utf8") : "",
        });
      });
    },
  );
}

// Built at run time, so no token-shaped text is ever in the source tree.
const token = () => {
  const alphabet =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
  const random = Array.from(
    { length: 36 },
    () => alphabet[randomInt(alphabet.length)],
  );
  return `value = "ghp_${random.join("")}"\n`;
};

describe("scanners catch what is planted", { concurrency: true }, () => {
  test("secrets: a clean repository passes", async () => {
    const run = await make(
      repo({ "docs/a.md": "nothing here\n" }),
      "secrets",
      "reports/gitleaks.sarif",
    );
    assert.equal(run.status, 0, run.log);
  });

  test("secrets: a token in docs/ is caught", async () => {
    const run = await make(
      repo({ "docs/a.md": token() }),
      "secrets",
      "reports/gitleaks.sarif",
    );
    assert.notEqual(run.status, 0, run.log);
    assert.match(run.report, /"ruleId": "github-pat"/);
  });

  test("secrets: a token deleted by a later commit is caught", async () => {
    const dir = repo({ "app.py": token() });
    commit(dir, { "app.py": "value = None\n" });
    const run = await make(dir, "secrets", "reports/gitleaks.sarif");
    assert.notEqual(run.status, 0, run.log);
    assert.match(run.report, /"ruleId": "github-pat"/);
  });

  test("secrets: a password in a connection URL is caught, a placeholder is not", async () => {
    const url = (password: string) =>
      `DB = "postgresql+asyncpg://admin:${password}@db.example.com/app"\n`;
    const report = "reports/gitleaks.sarif";
    const [safe, unsafe] = await Promise.all([
      make(repo({ "app.py": url("${DB_PASSWORD}") }), "secrets", report),
      make(
        repo({ "app.py": url(`pw${randomInt(1e9, 1e10)}`) }),
        "secrets",
        report,
      ),
    ]);
    assert.equal(safe.status, 0, safe.log);
    assert.notEqual(unsafe.status, 0, unsafe.log);
    assert.match(unsafe.report, /securedox-connection-string-password/);
  });

  test("secrets: an inline allow comment does not hide a token", async () => {
    const run = await make(
      repo({ "app.py": token().replace("\n", "  # gitleaks:allow\n") }),
      "secrets",
      "reports/gitleaks.sarif",
    );
    assert.notEqual(run.status, 0, run.log);
  });

  test("sast: safe code passes, unsafe HTML is caught", async () => {
    const page = (props: string) =>
      `export const A = ({ h }: { h: string }) => <div ${props} />;\n`;
    const report = "reports/semgrep.sarif";
    const [safe, unsafe] = await Promise.all([
      make(repo({ "src/a.tsx": page("title={h}") }), "sast", report),
      make(
        repo({
          "src/a.tsx": page(
            'className="x" dangerouslySetInnerHTML={{ __html: h }}',
          ),
        }),
        "sast",
        report,
      ),
    ]);
    assert.equal(safe.status, 0, safe.log);
    assert.notEqual(unsafe.status, 0, unsafe.log);
    const { results } = JSON.parse(unsafe.report).runs[0];
    assert.ok(
      results.some((result: { ruleId: string }) =>
        result.ruleId.endsWith("securedox-ts-no-dangerously-set-inner-html"),
      ),
      unsafe.report.slice(-2000),
    );
  });

  test("sast: SQL built from strings is caught despite nosemgrep, bound parameters pass", async () => {
    const report = "reports/semgrep.sarif";
    const query = (call: string) =>
      `from sqlalchemy import text\n\n\ndef find(db, name):\n    ${call}\n`;
    const [safe, unsafe] = await Promise.all([
      make(
        repo({
          "app.py": query(
            'db.execute(text("select 1 from u where n = :n"), {"n": name})',
          ),
        }),
        "sast",
        report,
      ),
      make(
        repo({
          "app.py": query(
            "db.execute(text(f\"select 1 from u where n = '{name}'\"))  # nosemgrep",
          ),
        }),
        "sast",
        report,
      ),
    ]);
    assert.equal(safe.status, 0, safe.log);
    assert.notEqual(unsafe.status, 0, unsafe.log);
    assert.match(unsafe.report, /securedox-no-string-built-sql/);
  });

  test("sca: a vulnerable package is caught with a ~= pin", async () => {
    const report = "reports/trivy-fs.json";
    // One after the other: Trivy locks its vulnerability database cache.
    const safe = await make(
      repo({ "requirements.txt": "pyyaml~=6.0.2\n" }),
      "sca",
      report,
    );
    assert.equal(safe.status, 0, safe.log);
    const unsafe = await make(
      repo({ "requirements.txt": "pyyaml~=5.3.0\n" }),
      "sca",
      report,
    );
    assert.notEqual(unsafe.status, 0, unsafe.log);
    assert.match(unsafe.report, /CVE-2020-1747/);
  });
});
