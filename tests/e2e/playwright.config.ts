import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "./specs",
  timeout: 60_000,
  expect: {
    timeout: 10_000,
  },
  fullyParallel: false,
  // Off by default, so the merge gate sees every failure as a failure. The
  // release lane sets PLAYWRIGHT_RETRIES=1 so scripts/check-flake-rate.ts
  // can count tests that fail and then pass on a retry ("flaky").
  retries: Number(process.env.PLAYWRIGHT_RETRIES ?? 0),
  reporter: [
    ["list"],
    ["json", { outputFile: "../reports/playwright-results.json" }],
    ["html", { outputFolder: "../reports/playwright-html", open: "never" }],
    // Screenshots and videos of failures in one file, for the run dashboard.
    [
      "./reporters/failure-media.ts",
      { outputFile: "../reports/playwright-failures.html" },
    ],
  ],
  use: {
    baseURL: process.env.WEB_BASE_URL ?? "http://localhost:3000",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: "retain-on-failure",
  },
  // The three engines real users run. The merge gate's cross_browser_smoke
  // area requires the smoke spec to pass in each one (risk-model.yml).
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
    {
      name: "firefox",
      use: { ...devices["Desktop Firefox"] },
    },
    {
      name: "webkit",
      use: { ...devices["Desktop Safari"] },
    },
  ],
});
