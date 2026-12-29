// Run dashboard: one page over the reports a CI run already produced.
//
//   node --experimental-strip-types scripts/reporting/build-dashboard.ts
//     --root .                    where reports/ and tests/reports/ live
//     --out reports/dashboard     output folder
//     --title "merge gate"        heading (optional)
//     --run-url <https url>       link back to the workflow run (optional)
//     --link "Label=https://..."  a Playwright report hosted elsewhere, once per
//                                 report. An empty url is skipped. With any
//                                 --link, no report is copied
//
// Writes, in the output folder:
//   index.html     self-contained page (no network requests): headline numbers,
//                  why tests failed, quarantined tests, service metrics, time
//                  per suite, slowest tests, results and risk areas
//   summary.md     the same headline as Markdown with a Mermaid chart, for
//                  $GITHUB_STEP_SUMMARY, where GitHub draws it on the run page
//   playwright/*   copies of the Playwright HTML reports that exist, linked
//                  from the page at their Speedboard tab, and of the page of
//                  failure screenshots and videos when a browser test failed
//
// Display only: it decides nothing. A report that is absent is shown as "not
// run", never as zero. Which reports exist is found by looking, so another
// repository can use it with its own report names.

import {
  cpSync,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import {
  METRICS_SCRIPT,
  METRICS_STYLE,
  renderMetrics,
  type Metrics,
} from "./metrics-charts.ts";
import {
  NEXT_STEP,
  blockedByEnvironment,
  classify,
  unhealthyServices,
  type Category,
} from "./classify-failures.ts";

export type Case = {
  name: string;
  suite: string;
  state: "passed" | "failed" | "skipped" | "flaky";
  seconds: number;
  /** Why it failed or was skipped, when the report says. */
  message: string;
};
export type Failure = {
  name: string;
  suite: string;
  category: Category;
  message: string;
};
type Rag = {
  status: string;
  metrics: { name: string; value: number; minimum: number | null }[];
  failures: string[];
  knownMisses: string[];
};
type Quarantined = {
  test: string;
  owner: string;
  issue: string;
  due: string | null;
  days_left: number | null;
  problem: string | null;
};
export type Suite = {
  name: string;
  passed: number;
  failed: number;
  skipped: number;
  flaky: number;
  seconds: number;
};
export type Link = { label: string; href: string };
type Tile = { label: string; value: string; note: string };
type AreaRow = { name: string; tier: string; status: string; result: string };
export type Dashboard = {
  suites: Suite[];
  slowest: Case[];
  tiles: Tile[];
  areas: AreaRow[];
  decision: string | null;
  metrics: Metrics | null;
  unreadable: string[];
  failures: Failure[];
  /** Tests that never ran because something they need was down. */
  blocked: number;
  unhealthy: string[];
  /** null when no suite that reads the quarantine list ran. */
  quarantine: Quarantined[] | null;
  /** `qip evaluate`; null when it did not run. */
  rag: Rag | null;
};

const REPORT_DIRS = ["reports", "tests/reports"];
const SLOWEST = 15;

type Json = Record<string, unknown>;
const asObject = (value: unknown): Json =>
  value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Json)
    : {};
const asList = (value: unknown): Json[] =>
  Array.isArray(value) ? value.map(asObject) : [];
const asNumber = (value: unknown): number | null =>
  typeof value === "number" && Number.isFinite(value) ? value : null;

function unescapeXml(text: string): string {
  return text
    .replaceAll("&lt;", "<")
    .replaceAll("&gt;", ">")
    .replaceAll("&quot;", '"')
    .replaceAll("&apos;", "'")
    .replace(/&#(\d+);/g, (_, code: string) =>
      String.fromCodePoint(Math.min(Number(code), 0x10ffff)),
    )
    .replaceAll("&amp;", "&");
}

export function junitCases(xml: string, suite: string): Case[] {
  const cases: Case[] = [];
  // Quoted values may hold ">" so attributes are matched as quoted pairs.
  const pattern =
    /<testcase\b((?:\s+[\w:-]+="[^"]*")*)\s*(?:\/>|>([\s\S]*?)<\/testcase>)/g;
  for (const [, attributes = "", body = ""] of xml.matchAll(pattern)) {
    const attribute = (name: string, from = attributes) =>
      unescapeXml(new RegExp(`\\s${name}="([^"]*)"`).exec(from)?.[1] ?? "");
    const [, , reason = "", detail = ""] =
      /<(failure|error|skipped)\b((?:\s+[\w:-]+="[^"]*")*)\s*\/?>([^<]*)/.exec(
        body,
      ) ?? [];
    cases.push({
      name: attribute("name"),
      suite,
      state: /<(failure|error)\b/.test(body)
        ? "failed"
        : /<skipped\b/.test(body)
          ? "skipped"
          : "passed",
      seconds: Number(attribute("time")) || 0,
      message: attribute("message", reason) || unescapeXml(detail).trim(),
    });
  }
  return cases;
}

export function playwrightCases(report: unknown, suite: string): Case[] {
  const cases: Case[] = [];
  const states: Record<string, Case["state"]> = {
    expected: "passed",
    unexpected: "failed",
    flaky: "flaky",
    skipped: "skipped",
  };
  const visit = (node: Json) => {
    for (const spec of asList(node.specs)) {
      for (const run of asList(spec.tests)) {
        const project = String(run.projectName ?? "");
        cases.push({
          name: String(spec.title) + (project ? ` [${project}]` : ""),
          suite,
          state: states[String(run.status)] ?? "failed",
          seconds:
            asList(run.results).reduce(
              (total, result) => total + (asNumber(result.duration) ?? 0),
              0,
            ) / 1000,
          message: asList(run.results)
            .map((result) => String(asObject(result.error).message ?? ""))
            .filter(Boolean)
            .join("\n")
            // Playwright colours its messages for a terminal.
            // eslint-disable-next-line no-control-regex
            .replace(/\u001b\[[0-9;]*m/g, ""),
        });
      }
    }
    asList(node.suites).forEach(visit);
  };
  visit(asObject(report));
  return cases;
}

function count(cases: Case[], state: Case["state"]): number {
  return cases.filter((item) => item.state === state).length;
}

export function collect(root: string): Dashboard {
  const cases: Case[] = [];
  const unreadable: string[] = [];
  const readJson = (path: string): Json | null => {
    if (!existsSync(join(root, path))) return null;
    try {
      return asObject(JSON.parse(readFileSync(join(root, path), "utf8")));
    } catch {
      unreadable.push(path);
      return null;
    }
  };

  for (const dir of REPORT_DIRS) {
    if (!existsSync(join(root, dir))) continue;
    for (const file of readdirSync(join(root, dir)).sort()) {
      const path = `${dir}/${file}`;
      if (/^junit-.+\.xml$/.test(file)) {
        const xml = readFileSync(join(root, path), "utf8");
        if (!/<testsuites?\b/.test(xml)) unreadable.push(path);
        cases.push(...junitCases(xml, file.slice(6, -4)));
      } else if (/playwright-results\.json$/.test(file)) {
        const prefix = file.replace(/-?playwright-results\.json$/, "");
        const report = readJson(path);
        if (report)
          cases.push(
            ...playwrightCases(report, `${prefix || "e2e"} (browser)`),
          );
      }
    }
  }

  const names = [...new Set(cases.map((item) => item.suite))];
  const suites = names
    .map((name) => {
      const own = cases.filter((item) => item.suite === name);
      return {
        name,
        passed: count(own, "passed"),
        failed: count(own, "failed"),
        skipped: count(own, "skipped"),
        flaky: count(own, "flaky"),
        seconds: own.reduce((total, item) => total + item.seconds, 0),
      };
    })
    .sort((a, b) => b.seconds - a.seconds);

  const failed = count(cases, "failed");
  const flaky = count(cases, "flaky");
  const tiles: Tile[] = [
    {
      label: "Tests run",
      value: cases.length
        ? String(cases.length - count(cases, "skipped"))
        : "not run",
      note: `${count(cases, "skipped")} skipped`,
    },
    {
      label: "Failed",
      value: cases.length ? String(failed) : "not run",
      note: `${flaky} flaky`,
    },
  ];

  const performance = readJson("reports/performance-summary.json");
  const p95 = asNumber(performance?.p95UploadLatencyMs);
  tiles.push({
    label: "Upload p95",
    value: p95 === null ? "not run" : `${Math.round(p95)} ms`,
    note:
      performance === null
        ? ""
        : `${String(performance.profile ?? "k6")}, ${asNumber(performance.errorRatePercent) ?? "?"}% errors`,
  });
  const capacity = readJson("reports/capacity.json");
  const ceiling = asNumber(capacity?.ceiling_rps);
  // The other lanes never measure capacity, so the tile appears only with data.
  if (capacity) {
    tiles.push({
      label: "Capacity",
      value: ceiling === null ? "unknown" : `${ceiling} uploads/s`,
      note: `${asNumber(asObject(capacity.environment).docker_cpus) ?? "?"} CPUs`,
    });
  }

  const stackStatus = join(root, "reports/stack-ps.txt");
  const quarantine = readJson("reports/quarantine.json");
  const rag = readJson("reports/rag-evaluation.json");
  const texts = (value: unknown) =>
    Array.isArray(value) ? value.map(String) : [];

  const gate =
    readJson("reports/merge-gate.json") ??
    readJson("reports/release-tier-policy.json");
  return {
    suites,
    slowest: [...cases]
      .sort((a, b) => b.seconds - a.seconds)
      .slice(0, SLOWEST)
      .filter((item) => item.seconds > 0),
    tiles,
    areas: asList(gate?.areas)
      .filter((area) => area.applicable !== false)
      .map((area) => ({
        name: String(area.name),
        tier: String(area.tier),
        status: String(area.status),
        result: String(area.result),
      })),
    metrics: readJson("reports/metrics.json") as Metrics | null,
    decision: typeof gate?.decision === "string" ? gate.decision : null,
    unreadable,
    rag: rag
      ? {
          status: String(rag.status),
          metrics: Object.entries(asObject(rag.metrics)).flatMap(
            ([name, value]) =>
              typeof value === "number"
                ? [
                    {
                      name,
                      value,
                      minimum: asNumber(asObject(rag.minimum)[name]),
                    },
                  ]
                : [],
          ),
          failures: texts(rag.failures),
          knownMisses: texts(rag.known_misses),
        }
      : null,
    failures: cases
      .filter((item) => item.state === "failed" || item.state === "flaky")
      .map((item) => ({
        name: item.name,
        suite: item.suite,
        category: classify(item.message, item.state),
        message: item.message,
      }))
      .sort((a, b) => a.category.localeCompare(b.category)),
    blocked: cases.filter((item) =>
      blockedByEnvironment(item.state, item.message),
    ).length,
    unhealthy: existsSync(stackStatus)
      ? unhealthyServices(readFileSync(stackStatus, "utf8"))
      : [],
    quarantine: quarantine
      ? asList(quarantine.entries).map((entry) => ({
          test: String(entry.test),
          owner: String(entry.owner),
          issue: String(entry.issue),
          due: typeof entry.due === "string" ? entry.due : null,
          days_left: asNumber(entry.days_left),
          problem: typeof entry.problem === "string" ? entry.problem : null,
        }))
      : null,
  };
}

// --- rendering ---------------------------------------------------------------

const escapeHtml = (text: string) =>
  text
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");

const firstLine = (text: string) => {
  const line = text.split("\n").find((item) => item.trim()) ?? "no message";
  return line.length > 200 ? `${line.slice(0, 200)}…` : line;
};

function environmentNotes(data: Dashboard): string[] {
  const notes: string[] = [];
  if (data.blocked > 0)
    notes.push(
      `${data.blocked} test(s) never ran: something they need was down.`,
    );
  if (data.unhealthy.length > 0)
    notes.push(`Not healthy at the end: ${data.unhealthy.join(", ")}.`);
  return notes;
}

function renderFailures(data: Dashboard): string {
  const notes = environmentNotes(data)
    .map((note) => `<p>🔴 ${escapeHtml(note)}</p>`)
    .join("");
  if (data.failures.length === 0) return `${notes}<p>No test failed.</p>`;
  return `${notes}<p>A first guess from the failure message. It changes no gate result.</p>
<table><tr><th>Likely cause</th><th>Test</th><th>Message</th><th>Next step</th></tr>${data.failures
    .map(
      (item) =>
        `<tr><td>${escapeHtml(item.category)}</td><td>${escapeHtml(item.name)}<br><small>${escapeHtml(item.suite)}</small></td><td>${escapeHtml(firstLine(item.message))}</td><td>${escapeHtml(NEXT_STEP[item.category])}</td></tr>`,
    )
    .join("")}</table>`;
}

function renderQuarantine(rows: Quarantined[]): string {
  if (rows.length === 0) return "<p>No test is quarantined.</p>";
  return `<table><tr><th>Test</th><th>Owner</th><th>Issue</th><th>Fix by</th><th>State</th></tr>${rows
    .map((row) => {
      const issue = /^https:\/\//.test(row.issue)
        ? `<a href="${escapeHtml(row.issue)}">issue</a>`
        : "none";
      const state = row.problem
        ? `🔴 not excused: ${row.problem}`
        : `🟠 ${row.days_left ?? "?"} day(s) left`;
      return `<tr><td>${escapeHtml(row.test)}</td><td>${escapeHtml(row.owner)}</td><td>${issue}</td><td>${escapeHtml(row.due ?? "none")}</td><td>${escapeHtml(state)}</td></tr>`;
    })
    .join("")}</table>`;
}

function renderRag(rag: Rag): string {
  const failures = rag.failures
    .map((item) => `<p>🔴 ${escapeHtml(item)}</p>`)
    .join("");
  const misses =
    rag.knownMisses.length > 0
      ? `<p>Known blind spots: ${escapeHtml(rag.knownMisses.join(", "))}.</p>`
      : "";
  return `${failures}<table><tr><th>Metric</th><th class="n">Score</th><th class="n">Minimum</th></tr>${rag.metrics
    .map(
      (metric) =>
        `<tr><td>${escapeHtml(metric.name.replaceAll("_", " "))}</td><td class="n">${metric.value}</td><td class="n">${metric.minimum ?? "none"}</td></tr>`,
    )
    .join("")}</table>${misses}`;
}

const duration = (seconds: number) =>
  seconds >= 60
    ? `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`
    : `${seconds.toFixed(1)}s`;

const suiteMark = (suite: Suite) =>
  suite.failed > 0
    ? "🔴 failed"
    : suite.flaky > 0
      ? "🟠 flaky"
      : suite.passed > 0
        ? "🟢 passed"
        : "⚪ skipped";

const areaMark = (area: AreaRow) =>
  ({ pass: "🟢 pass", block: "🔴 blocks", warn: "🟠 warning" })[area.result] ??
  "⚪ not judged";

function bars(
  rows: { label: string; seconds: number; note: string }[],
): string {
  const longest = Math.max(...rows.map((row) => row.seconds), 0.001);
  return rows
    .map((row) => {
      const label = escapeHtml(row.label);
      const width = Math.max((row.seconds / longest) * 100, 0.3).toFixed(1);
      const tip = escapeHtml(`${duration(row.seconds)} · ${row.note}`);
      return `<div class="bar" tabindex="0" data-tip="${tip}"><span class="name" title="${label}">${label}</span><span class="track"><i style="width:calc((100% - 5rem) * ${Number(width) / 100})"></i><b>${duration(row.seconds)}</b></span></div>`;
    })
    .join("\n");
}

const STYLE = `
:root{color-scheme:light;--page:#f9f9f9;--surface:#fff;--ink:#191919;--ink2:#666;--line:#e7e7e7;--series:#257de0}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0b0b0b;--surface:#191919;--ink:#efefef;--ink2:#9c9c9c;--line:#303030;--series:#338ced}}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1000px;margin:auto;padding:24px 16px 64px}h1{font-size:24px;margin:0 0 4px}h2{font-size:16px;margin:0 0 12px}
p{color:var(--ink2);margin:0 0 16px}a{color:var(--series)}section{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:16px;margin-top:16px;overflow-x:auto}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:16px}.tiles span,.tiles small{display:block;color:var(--ink2)}.tiles strong{font-size:26px;font-weight:600}
.bar{position:relative;display:grid;grid-template-columns:minmax(110px,38%) 1fr;gap:12px;align-items:center;padding:4px 0}
.bar .name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.track{display:flex;align-items:center;gap:8px}.track i{height:14px;background:var(--series);border-radius:0 4px 4px 0}
.track b{font-weight:400;color:var(--ink2);white-space:nowrap}.bar:hover i,.bar:focus i{filter:brightness(1.15)}
.bar:hover::after,.bar:focus::after{content:attr(data-tip);position:absolute;right:0;top:-1.6em;z-index:1;background:var(--ink);color:var(--surface);padding:2px 8px;border-radius:4px;font-size:13px}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 12px 6px 0;border-bottom:1px solid var(--line)}th{color:var(--ink2);font-weight:500}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
`;

export function renderHtml(
  data: Dashboard,
  options: { title: string; runUrl: string | null; playwright: Link[] },
): string {
  const section = (heading: string, body: string) =>
    `<section><h2>${heading}</h2>\n${body}\n</section>`;
  const parts: string[] = [
    section(
      "Overview",
      `<div class="tiles">${data.tiles
        .map(
          (tile) =>
            `<div><span>${escapeHtml(tile.label)}</span><strong>${escapeHtml(tile.value)}</strong><small>${escapeHtml(tile.note)}</small></div>`,
        )
        .join("")}</div>`,
    ),
  ];
  if (data.unreadable.length > 0) {
    parts.push(
      section(
        "🔴 Unreadable reports",
        `<p>${data.unreadable.map(escapeHtml).join(", ")}</p>`,
      ),
    );
  }
  if (data.suites.length > 0)
    parts.push(section("Why tests failed", renderFailures(data)));
  if (data.quarantine)
    parts.push(section("Quarantine", renderQuarantine(data.quarantine)));
  if (data.rag)
    parts.push(
      section(
        `RAG evaluation: ${escapeHtml(data.rag.status)}`,
        renderRag(data.rag),
      ),
    );
  if (options.playwright.length > 0) {
    parts.push(
      section(
        "Browser test reports",
        `<p>Playwright's own report. The Speedboard tab charts test time; open a test for its step waterfall. When a browser test failed, its screenshots, videos and trace are on a page of their own.</p><ul>${options.playwright
          .map(
            (link) =>
              `<li><a href="${escapeHtml(link.href)}">${escapeHtml(link.label)}</a></li>`,
          )
          .join("")}</ul>`,
      ),
    );
  }
  parts.push(
    section(
      "Service metrics",
      data.metrics
        ? renderMetrics(data.metrics)
        : "<p>Not collected in this run.</p>",
    ),
  );
  if (data.suites.length > 0) {
    parts.push(
      section(
        "Test time by suite",
        bars(
          data.suites.map((suite) => ({
            label: suite.name,
            seconds: suite.seconds,
            note: `${suite.passed + suite.failed + suite.flaky} tests`,
          })),
        ),
      ),
      section(
        "Slowest tests",
        bars(
          data.slowest.map((item) => ({
            label: item.name,
            seconds: item.seconds,
            note: `${item.suite}, ${item.state}`,
          })),
        ),
      ),
      section(
        "Results by suite",
        `<table><tr><th>Suite</th><th>Result</th><th class="n">Passed</th><th class="n">Failed</th><th class="n">Flaky</th><th class="n">Skipped</th><th class="n">Time</th></tr>${data.suites
          .map(
            (suite) =>
              `<tr><td>${escapeHtml(suite.name)}</td><td>${suiteMark(suite)}</td><td class="n">${suite.passed}</td><td class="n">${suite.failed}</td><td class="n">${suite.flaky}</td><td class="n">${suite.skipped}</td><td class="n">${duration(suite.seconds)}</td></tr>`,
          )
          .join("")}</table>`,
      ),
    );
  }
  if (data.areas.length > 0) {
    parts.push(
      section(
        `Risk areas${data.decision ? `: ${escapeHtml(data.decision)}` : ""}`,
        `<table><tr><th>Area</th><th>Tier</th><th>Evidence</th><th>Result</th></tr>${data.areas
          .map(
            (area) =>
              `<tr><td>${escapeHtml(area.name)}</td><td>${escapeHtml(area.tier)}</td><td>${escapeHtml(area.status)}</td><td>${escapeHtml(areaMark(area))}</td></tr>`,
          )
          .join("")}</table>`,
      ),
    );
  }
  const link =
    options.runUrl && /^https:\/\//.test(options.runUrl)
      ? ` <a href="${escapeHtml(options.runUrl)}">Open the workflow run</a>`
      : "";
  return `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${escapeHtml(options.title)}</title><style>${STYLE}${METRICS_STYLE}</style></head>
<body><main><h1>${escapeHtml(options.title)}</h1><p>Built ${new Date().toISOString().slice(0, 16).replace("T", " ")} UTC.${link}</p>
${parts.join("\n")}
</main><script>${METRICS_SCRIPT}</script></body></html>
`;
}

export function renderSummary(data: Dashboard, title: string): string {
  const lines = [
    `## ${title}`,
    "",
    `| ${data.tiles.map((tile) => tile.label).join(" | ")} |`,
    `| ${data.tiles.map(() => "---").join(" | ")} |`,
    `| ${data.tiles.map((tile) => `**${tile.value}** ${tile.note}`.trim()).join(" | ")} |`,
    "",
  ];
  if (data.unreadable.length > 0)
    lines.push(`🔴 Unreadable reports: ${data.unreadable.join(", ")}`, "");
  if (data.failures.length > 0) {
    const counts = new Map<Category, number>();
    for (const { category } of data.failures)
      counts.set(category, (counts.get(category) ?? 0) + 1);
    lines.push(
      `Likely causes: ${[...counts].map(([name, total]) => `${name} ${total}`).join(", ")}`,
      "",
    );
  }
  for (const note of environmentNotes(data)) lines.push(`🔴 ${note}`, "");
  if (data.suites.length > 0) {
    // Mermaid breaks on quotes in labels; report names never need them.
    const labels = data.suites.map(
      (suite) => `"${suite.name.replace(/[^\w ().-]/g, "_")}"`,
    );
    lines.push(
      "```mermaid",
      "xychart-beta horizontal",
      '  title "Test time by suite (seconds)"',
      `  x-axis [${labels.join(", ")}]`,
      '  y-axis "seconds" 0 --> ' +
        Math.max(1, Math.ceil(data.suites[0]?.seconds ?? 1)),
      `  bar [${data.suites.map((suite) => suite.seconds.toFixed(1)).join(", ")}]`,
      "```",
      "",
    );
  }
  return lines.join("\n");
}

export function build(options: {
  root: string;
  out: string;
  title: string;
  runUrl: string | null;
  links?: Link[];
}): Dashboard {
  const data = collect(options.root);
  mkdirSync(options.out, { recursive: true });
  const copies = join(options.out, "playwright");
  rmSync(copies, { recursive: true, force: true });
  const playwright = options.links ?? [];
  const reports = join(options.root, "tests/reports");
  if (!options.links && existsSync(reports)) {
    const failures = "playwright-failures.html";
    if (existsSync(join(reports, failures))) {
      cpSync(join(reports, failures), join(copies, failures));
      playwright.push({
        label: "Failure screenshots and videos",
        href: `playwright/${failures}`,
      });
    }
    for (const name of readdirSync(reports).sort()) {
      if (
        !name.endsWith("playwright-html") ||
        !existsSync(join(reports, name, "index.html"))
      )
        continue;
      cpSync(join(reports, name), join(copies, name), { recursive: true });
      playwright.push({
        label: name,
        href: `playwright/${encodeURIComponent(name)}/index.html#?speedboard`,
      });
    }
  }
  writeFileSync(
    join(options.out, "index.html"),
    renderHtml(data, { ...options, playwright }),
  );
  writeFileSync(
    join(options.out, "summary.md"),
    renderSummary(data, options.title),
  );
  return data;
}

if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(resolve(process.argv[1])).href
) {
  const argument = (name: string) => {
    const index = process.argv.indexOf(`--${name}`);
    return index > 0 ? (process.argv[index + 1] ?? null) : null;
  };
  const linkArguments = process.argv.filter(
    (_, index) => process.argv[index - 1] === "--link",
  );
  const links = linkArguments.flatMap((text) => {
    const at = text.indexOf("=");
    const href = text.slice(at + 1);
    return /^https:\/\//.test(href) ? [{ label: text.slice(0, at), href }] : [];
  });
  const out = argument("out") ?? "reports/dashboard";
  const data = build({
    root: argument("root") ?? ".",
    out,
    title: argument("title") ?? "Test run dashboard",
    runUrl: argument("run-url"),
    links: linkArguments.length > 0 ? links : undefined,
  });
  console.log(
    `${join(out, "index.html")}: ${data.suites.length} suite(s), ${data.unreadable.length} unreadable report(s)`,
  );
}
