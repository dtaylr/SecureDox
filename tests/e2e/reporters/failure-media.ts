// Playwright reporter: one HTML page with the screenshots, videos and traces of
// every failed or flaky test inside it.
//
// Playwright's own report keeps those in separate files, so they are missing
// when only its index.html is opened, which is how the run dashboard links it.
// This page needs no other file. It is written only when a test failed, and an
// earlier run's page is removed, so its presence means there is something to see.

import { mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import type {
  FullConfig,
  Reporter,
  Suite,
  TestCase,
  TestResult,
} from "@playwright/test/reporter";

type Attachment = TestResult["attachments"][number];
type Options = {
  outputFile?: string;
  maxMegabytes?: number;
  configDir?: string;
};

const escapeHtml = (text: string): string =>
  text
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");

/** What to embed first when not everything fits; -1 is not shown at all. */
const priority = ({ contentType, name }: Attachment): number =>
  /^image\/(png|jpeg|webp)$/.test(contentType)
    ? 0
    : /^video\/(webm|mp4)$/.test(contentType)
      ? 1
      : name === "trace" && contentType === "application/zip"
        ? 2
        : -1;

const STYLE = `
:root{color-scheme:light dark}body{font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;max-width:1000px;margin:auto;padding:24px 16px 64px}
article{border:1px solid #8884;border-radius:8px;padding:16px;margin-top:16px}h1{font-size:24px;margin:0}h2{font-size:17px;margin:0}h3{font-size:14px;margin:16px 0 8px}
pre{overflow-x:auto;background:#8882;padding:12px;border-radius:4px;font-size:13px}figure{margin:0 0 16px}img,video{max-width:100%;border:1px solid #8884}figcaption{font-size:13px;opacity:.75}`;

export default class FailureMediaReporter implements Reporter {
  private readonly output: string;
  private readonly limit: number;
  private root: Suite | undefined;

  constructor(options: Options = {}) {
    this.output = resolve(
      options.configDir ?? ".",
      options.outputFile ?? "playwright-failures.html",
    );
    this.limit = (options.maxMegabytes ?? 60) * 1024 * 1024;
  }

  printsToStdio(): boolean {
    return false;
  }

  onBegin(_config: FullConfig, suite: Suite): void {
    this.root = suite;
    rmSync(this.output, { force: true });
  }

  onEnd(): void {
    const tests = (this.root?.allTests() ?? []).filter((test) =>
      ["unexpected", "flaky"].includes(test.outcome()),
    );
    if (tests.length === 0) return;
    const media = this.embed(tests);
    mkdirSync(dirname(this.output), { recursive: true });
    writeFileSync(
      this.output,
      `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Browser test failures</title><style>${STYLE}</style></head>
<body><h1>Browser test failures</h1><p>${tests.length} failed or flaky. To replay a trace, download it and open it at <a href="https://trace.playwright.dev">trace.playwright.dev</a>, which reads it in your browser.</p>
${tests.map((test) => this.renderTest(test, media)).join("\n")}
</body></html>
`,
    );
  }

  /** Attachments as markup: all screenshots first, then videos, then traces,
   * until the page is full. What is left out is named, not dropped silently. */
  private embed(tests: TestCase[]): Map<Attachment, string> {
    const wanted = tests
      .flatMap((test) => test.results.flatMap((result) => result.attachments))
      .filter((item) => priority(item) >= 0)
      .sort((a, b) => priority(a) - priority(b));
    const media = new Map<Attachment, string>();
    let used = 0;
    for (const item of wanted) {
      const name = escapeHtml(item.name);
      let content: Buffer | undefined;
      try {
        content =
          item.body ?? (item.path ? readFileSync(item.path) : undefined);
      } catch {
        content = undefined;
      }
      if (!content) {
        media.set(item, `<p>${name}: the file is missing.</p>`);
        continue;
      }
      if (used + content.length > this.limit) {
        media.set(
          item,
          `<p>${name}: left out, the page is full. It is in the zipped evidence artifact.</p>`,
        );
        continue;
      }
      used += content.length;
      const source = `data:${item.contentType};base64,${content.toString("base64")}`;
      const kind = priority(item);
      media.set(
        item,
        kind === 0
          ? `<figure><img alt="${name}" src="${source}"><figcaption>${name}</figcaption></figure>`
          : kind === 1
            ? `<figure><video controls preload="metadata" src="${source}"></video><figcaption>${name}</figcaption></figure>`
            : `<p><a download="trace.zip" href="${source}">Download the trace</a></p>`,
      );
    }
    return media;
  }

  private renderTest(test: TestCase, media: Map<Attachment, string>): string {
    const title = test.titlePath().filter(Boolean).join(" › ");
    const attempts = test.results
      .filter(
        (result) => result.status !== "passed" && result.status !== "skipped",
      )
      .map((result) => {
        const message = result.errors
          .map((error) => error.message ?? error.value ?? "")
          .join("\n\n")
          // Playwright colours its messages for a terminal.
          // eslint-disable-next-line no-control-regex
          .replace(/\u001b\[[0-9;]*m/g, "");
        const shown = result.attachments
          .filter((item) => media.has(item))
          .sort((a, b) => priority(a) - priority(b))
          .map((item) => media.get(item));
        return `<h3>Attempt ${result.retry + 1}: ${result.status}</h3><pre>${escapeHtml(message)}</pre>${shown.join("\n") || "<p>Nothing was captured.</p>"}`;
      });
    const state = test.outcome() === "flaky" ? "🟠 flaky" : "🔴 failed";
    return `<article><h2>${state}: ${escapeHtml(title)}</h2>${attempts.join("\n")}</article>`;
  }
}
