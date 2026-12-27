// node --experimental-strip-types --test tests/reporting/build-dashboard.test.ts
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, test } from "node:test";
import {
  build,
  collect,
  junitCases,
  playwrightCases,
} from "../../scripts/reporting/build-dashboard.ts";

let root = "";
const put = (path: string, text: string) => {
  mkdirSync(join(root, path, ".."), { recursive: true });
  writeFileSync(join(root, path), text);
};
const page = () => readFileSync(join(root, "out/index.html"), "utf8");
const run = () =>
  build({ root, out: join(root, "out"), title: "t", runUrl: null });

beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), "dashboard-"));
});
afterEach(() => rmSync(root, { recursive: true, force: true }));

test("JUnit states and times are read, including names with entities and '>'", () => {
  const cases = junitCases(
    `<testsuites><testsuite>
      <testcase classname="a" name="ok[x-&gt;y]" time="1.5" />
      <testcase classname="a" name="a>b" time="2"><failure message="x">boom</failure></testcase>
      <testcase classname="a" name="s" time="0"><skipped/></testcase>
      <testcase classname="a" name="e" time="3"><error/></testcase>
    </testsuite></testsuites>`,
    "api",
  );
  assert.deepEqual(
    cases.map((item) => [item.name, item.state, item.seconds]),
    [
      ["ok[x->y]", "passed", 1.5],
      ["a>b", "failed", 2],
      ["s", "skipped", 0],
      ["e", "failed", 3],
    ],
  );
});

test("Playwright retries add up, nested suites count, an unknown status is a failure", () => {
  const spec = (title: string, status: string, ...durations: number[]) => ({
    title,
    tests: [
      {
        projectName: "webkit",
        status,
        results: durations.map((duration) => ({ duration })),
      },
    ],
  });
  const cases = playwrightCases(
    {
      suites: [
        {
          specs: [spec("a", "flaky", 1000, 500)],
          suites: [{ specs: [spec("b", "new-status", 10)] }],
        },
      ],
    },
    "e2e",
  );
  assert.deepEqual(
    cases.map((item) => [item.name, item.state, item.seconds]),
    [
      ["a [webkit]", "flaky", 1.5],
      ["b [webkit]", "failed", 0.01],
    ],
  );
});

test("with no reports the page says 'not run', never zero", () => {
  const data = run();
  assert.deepEqual(
    data.tiles.map((tile) => tile.value),
    ["not run", "not run", "not run"],
  );
  assert.equal(data.suites.length, 0);
});

test("a corrupt report is named on the page, not dropped", () => {
  put("reports/junit-api.xml", "truncated");
  put("reports/performance-summary.json", "{");
  assert.deepEqual(run().unreadable, [
    "reports/junit-api.xml",
    "reports/performance-summary.json",
  ]);
  assert.match(page(), /Unreadable reports/);
});

test("test names are untrusted: markup is escaped", () => {
  put(
    "reports/junit-api.xml",
    '<testsuites><testcase name="&lt;script&gt;alert(1)&lt;/script&gt;" time="1"/></testsuites>',
  );
  run();
  assert.ok(!page().includes("<script"));
  assert.ok(page().includes("&lt;script&gt;alert(1)"));
});

test("a failing suite is marked, and Playwright reports are copied and linked", () => {
  put(
    "reports/junit-db.xml",
    '<testsuites><testcase name="x" time="1"><failure/></testcase></testsuites>',
  );
  put("tests/reports/playwright-html/index.html", "report");
  run();
  assert.match(page(), /db<\/td><td>🔴 failed/);
  assert.match(page(), /playwright\/playwright-html\/index\.html#\?speedboard/);
  assert.ok(
    existsSync(join(root, "out/playwright/playwright-html/index.html")),
  );
  assert.match(
    readFileSync(join(root, "out/summary.md"), "utf8"),
    /```mermaid\nxychart-beta horizontal/,
  );
});

test("reports hosted elsewhere are linked and not copied; an empty url is skipped", () => {
  put("tests/reports/playwright-html/index.html", "report");
  execFileSync(process.execPath, [
    "--no-warnings",
    "--experimental-strip-types",
    "scripts/reporting/build-dashboard.ts",
    ...["--root", root, "--out", join(root, "out")],
    ...[
      "--link",
      "End-to-end=https://example.test/a?b=1",
      "--link",
      "Security=",
    ],
  ]);
  assert.match(page(), /<a href="https:\/\/example\.test\/a\?b=1">End-to-end</);
  assert.ok(!page().includes("Security"));
  assert.ok(!existsSync(join(root, "out/playwright")));
});

test("areas a change does not touch are left out", () => {
  put(
    "reports/merge-gate.json",
    JSON.stringify({
      decision: "BLOCK",
      areas: [
        { name: "auth", tier: "P0", status: "failed", result: "block" },
        { name: "chaos", tier: "P2", result: "ignore", applicable: false },
      ],
    }),
  );
  assert.deepEqual(
    collect(root).areas.map((area) => area.name),
    ["auth"],
  );
});
