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

import FailureMediaReporter from "../e2e/reporters/failure-media.ts";
import {
  classify,
  unhealthyServices,
} from "../../scripts/reporting/classify-failures.ts";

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
  // The page has one script of its own, for the metrics charts.
  assert.ok(!page().includes("<script>alert"));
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

test("a failure is classified by its message, and an unknown one is not guessed", () => {
  const expected: [string, string][] = [
    [
      'failed on setup with "httpx.ConnectError: [Errno 61] Connection refused"',
      "environment",
    ],
    ["Error: page.goto: net::ERR_CONNECTION_REFUSED", "environment"],
    [
      "httpx.HTTPStatusError: Server error '503 Service Unavailable' for url",
      "environment",
    ],
    ["AssertionError: assert 'DUPLICATE_DOCUMENT' == 'NOT_FOUND'", "test data"],
    ["fixture 'admin_apx' not found", "test code"],
    [
      "Error: strict mode violation: getByText('Done') resolved to 2 elements",
      "test code",
    ],
    [
      "AssertionError: Timed out waiting for document 1; last value was None",
      "timing",
    ],
    ["AssertionError: assert 200 == 404", "product"],
    ["assert 503 == 202", "product"],
    ["Error: expect(locator).toBeVisible() failed", "product"],
    ["KeyError: 'id'", "unclassified"],
    ["", "unclassified"],
  ];
  for (const [message, category] of expected)
    assert.equal(classify(message, "failed"), category, message);
  assert.equal(classify("AssertionError", "flaky"), "flaky");
});

test("the page and the summary say why tests failed", () => {
  put(
    "reports/junit-api.xml",
    `<testsuites><testsuite>
      <testcase name="down" time="1"><error message="httpx.ConnectError: &lt;b&gt;refused">x</error></testcase>
      <testcase name="wrong" time="1"><failure message="AssertionError: assert 200 == 404&#10; + where">x</failure></testcase>
      <testcase name="never ran" time="0"><skipped type="pytest.skip" message="SecureDox API is not running; start it">x</skipped></testcase>
      <testcase name="opt in" time="0"><skipped message="set SECUREDOX_CHAOS=1"/></testcase>
    </testsuite></testsuites>`,
  );
  put(
    "reports/stack-ps.txt",
    "NAME STATUS\nsecuredox-api-1 Up 2 minutes (healthy)\nsecuredox-worker-1 Up 2 minutes (unhealthy)\n",
  );
  const data = run();
  assert.deepEqual(
    data.failures.map((item) => [item.name, item.category]),
    [
      ["down", "environment"],
      ["wrong", "product"],
    ],
  );
  assert.equal(data.blocked, 1);
  assert.equal(
    data.failures[1]?.message,
    "AssertionError: assert 200 == 404\n + where",
  );
  assert.ok(!page().includes("<b>refused"));
  const summary = readFileSync(join(root, "out/summary.md"), "utf8");
  assert.match(summary, /Likely causes: environment 1, product 1/);
  assert.match(summary, /1 test\(s\) never ran/);
  assert.match(summary, /Not healthy at the end: securedox-worker-1/);
});

test("a healthy stack is not blamed", () => {
  assert.deepEqual(unhealthyServices("api Up 3 minutes (healthy)\n"), []);
});

test("quarantined tests are listed with the days left", () => {
  assert.equal(run().quarantine, null);
  const entry = {
    test: "tests/a.py::b",
    owner: "qa",
    issue: "javascript:alert(1)",
    due: "2027-01-04",
    days_left: 7,
    problem: null,
  };
  put(
    "reports/quarantine.json",
    JSON.stringify({
      entries: [entry, { ...entry, problem: "overdue since 2027-01-04" }],
    }),
  );
  run();
  assert.match(page(), /🟠 7 day\(s\) left/);
  assert.match(page(), /🔴 not excused: overdue since 2027-01-04/);
  assert.ok(!page().includes("javascript:"));
});

test("RAG scores are shown beside their minimum, and a missing run is not a score", () => {
  run();
  assert.ok(!page().includes("RAG evaluation"));
  put(
    "reports/rag-evaluation.json",
    JSON.stringify({
      status: "failed",
      metrics: { recall_at_8: 0.41 },
      minimum: { recall_at_8: 0.45 },
      failures: ["recall_at_8 0.41 is below 0.45"],
      known_misses: ["contradiction"],
    }),
  );
  run();
  assert.match(page(), /RAG evaluation: failed/);
  assert.match(page(), /recall at 8<\/td><td class="n">0.41<\/td>/);
  assert.match(page(), /🔴 recall_at_8 0.41 is below 0.45/);
  assert.match(page(), /Known blind spots: contradiction/);
});

type Shown = {
  name: string;
  contentType: string;
  body?: Buffer;
  path?: string;
};
const failureReport = (
  outcome: string,
  attachments: Shown[],
  maxMegabytes?: number,
): string | null => {
  const outputFile = join(root, "tests/reports/playwright-failures.html");
  const reporter = new FailureMediaReporter({ outputFile, maxMegabytes });
  const attempt = {
    status: "failed",
    retry: 0,
    errors: [{ message: "\u001b[31mexpected <b>\u001b[0m" }],
    attachments,
  };
  const suite = {
    allTests: () => [
      {
        outcome: () => outcome,
        titlePath: () => ["", "webkit", "<script>alert(1)</script>"],
        results: [attempt],
      },
    ],
  };
  reporter.onBegin({} as never, suite as never);
  reporter.onEnd();
  return existsSync(outputFile) ? readFileSync(outputFile, "utf8") : null;
};
const screenshot = {
  name: "screenshot",
  contentType: "image/png",
  body: Buffer.alloc(600_000, "i"),
};
const video = {
  name: "video",
  contentType: "video/webm",
  body: Buffer.alloc(600_000, "v"),
};

test("failure media is inside the page, which needs no other file", () => {
  for (const outcome of ["unexpected", "flaky"]) {
    const html = failureReport(outcome, [video, screenshot]) ?? "";
    assert.ok(
      html.includes(
        `<img alt="screenshot" src="data:image/png;base64,${screenshot.body.toString("base64")}"`,
      ),
    );
    assert.match(html, /<video [^>]*src="data:video\/webm;base64,/);
    assert.ok(html.includes("expected &lt;b&gt;</pre>"));
    assert.ok(!html.includes("<script>"));
  }
});

test("a full page keeps screenshots before videos and names what it left out", () => {
  const html = failureReport("unexpected", [video, screenshot], 1) ?? "";
  assert.match(html, /<img /);
  assert.doesNotMatch(html, /<video /);
  assert.match(html, /video: left out/);
});

test("a lost file is named, and markup is never embedded as media", () => {
  const html =
    failureReport("unexpected", [
      {
        name: "screenshot",
        contentType: "image/png",
        path: join(root, "gone"),
      },
      { name: "page", contentType: "text/html", body: Buffer.from("x") },
      { name: "drawing", contentType: "image/svg+xml", body: Buffer.from("x") },
    ]) ?? "";
  assert.match(html, /screenshot: the file is missing/);
  assert.doesNotMatch(html, /data:/);
});

test("a run without failures removes the page an earlier run left", () => {
  assert.ok(failureReport("unexpected", [screenshot]));
  assert.equal(failureReport("expected", []), null);
});

test("the dashboard links the failure page only when there is one", () => {
  run();
  assert.ok(!page().includes("playwright-failures.html"));
  failureReport("unexpected", [screenshot]);
  run();
  assert.match(page(), /href="playwright\/playwright-failures\.html"/);
  assert.ok(existsSync(join(root, "out/playwright/playwright-failures.html")));
});
