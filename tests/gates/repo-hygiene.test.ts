// Security rules about the repository itself that no scanner enforces.
// Run: yarn test:gates

import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { describe, test } from "node:test";
import { parse } from "yaml";

const tracked = execFileSync("git", ["ls-files"], { encoding: "utf8" })
  .split("\n")
  .filter(Boolean);
const read = (path: string) => readFileSync(path, "utf8");

/** What security/policies/container-policy.yml requires and a Dockerfile lacks. */
function containerViolations(dockerfile: string): string[] {
  const lines = dockerfile
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line && !line.startsWith("#"));
  const values = (from: string[], keyword: string) =>
    from
      .filter((line) => line.toUpperCase().startsWith(`${keyword} `))
      .map((line) => line.slice(keyword.length + 1).trim());

  const images = values(lines, "FROM").map((from) =>
    from.split(/\s+/).filter((word) => !word.startsWith("--")),
  );
  const stages = new Set(images.map(([, , alias]) => alias).filter(Boolean));
  // Only the last stage ships.
  const last = lines.findLastIndex((line) => /^FROM /i.test(line));
  const shipped = lines.slice(last);

  const found: string[] = [];
  for (const [image = ""] of images) {
    const name = image.split("@")[0]?.split("/").pop() ?? "";
    if (!stages.has(image) && (!name.includes(":") || name.endsWith(":latest")))
      found.push("no_latest_tag");
  }
  if (!/slim|alpine|distroless/.test(images.at(-1)?.[0] ?? ""))
    found.push("minimal_base_image");
  if (/^(root|0)?(:|$)/.test(values(shipped, "USER").at(-1) ?? ""))
    found.push("non_root_user");
  if (/^(NONE)?$/i.test(values(shipped, "HEALTHCHECK").at(-1) ?? ""))
    found.push("healthcheck");
  return found;
}

describe("container policy", () => {
  const policy = parse(read("security/policies/container-policy.yml")) as {
    images: { require: Record<string, boolean> };
    dockerfiles: { paths: string[] };
  };

  test("lists every Dockerfile", () => {
    const files = tracked.filter((file) =>
      /(^|\/)([^/]*\.)?Dockerfile[^/]*$/.test(file),
    );
    assert.deepEqual([...policy.dockerfiles.paths].sort(), files.sort());
  });

  for (const path of policy.dockerfiles.paths) {
    test(`${path} meets it`, () => {
      const required = containerViolations(read(path)).filter(
        (rule) => policy.images.require[rule],
      );
      assert.deepEqual(required, []);
    });
  }

  test("each violation is caught", () => {
    const good =
      "FROM node:24-alpine AS build\nFROM a/b:1-slim@sha256:0\nUSER app\nHEALTHCHECK CMD true\n";
    const cases: [string, string, string[]][] = [
      ["", "", []],
      [
        "b:1-slim@sha256:0",
        "b:latest",
        ["no_latest_tag", "minimal_base_image"],
      ],
      ["node:24-alpine", "node", ["no_latest_tag"]],
      ["1-slim", "1", ["minimal_base_image"]],
      ["USER app", "USER app\nUSER root", ["non_root_user"]],
      ["USER app", "USER 0:0", ["non_root_user"]],
      ["USER app\n", "", ["non_root_user"]],
      ["HEALTHCHECK CMD true", "HEALTHCHECK NONE", ["healthcheck"]],
      ["HEALTHCHECK CMD true", "", ["healthcheck"]],
    ];
    for (const [from, to, expected] of cases) {
      assert.deepEqual(containerViolations(good.replace(from, to)), expected);
    }
  });
});

describe("files that hold secrets", () => {
  const ignored = (path: string) =>
    spawnSync("git", ["check-ignore", "-q", "--no-index", path]).status === 0;

  test("git ignores them", () => {
    for (const path of [
      ".env",
      ".env.production",
      "apps/web/.env.staging",
      "env.local",
      "service-account.json",
      "infra/gcp-credentials.json",
      "id_rsa",
      "id_ed25519",
      "cert.p12",
      "cert.pfx",
      "server.key",
    ]) {
      assert.ok(ignored(path), `${path} could be committed`);
    }
  });

  test("the example file and source code stay tracked", () => {
    for (const path of [".env.example", "apps/web/.env.example", "a/env.py"]) {
      assert.ok(!ignored(path), `${path} is ignored`);
    }
  });

  test("Docker builds do not copy them", () => {
    const lines = read(".dockerignore").split("\n");
    assert.ok(lines.includes("**/.env") && lines.includes("**/.env.*"));
  });
});

test("no inline comment silences the infrastructure scanners", () => {
  // Trivy and Checkov cannot be told to ignore these comments. The scanners
  // that can are told to in the Makefile.
  const found = tracked
    .filter((file) => file.startsWith("infra/") || /Dockerfile/.test(file))
    .filter((file) =>
      /trivy:ignore|tfsec:ignore|checkov:skip/.test(read(file)),
    );
  assert.deepEqual(found, []);
});

describe("scanner downloads", () => {
  test("workflows download through the pinned, retrying installer", () => {
    for (const file of tracked.filter((f) =>
      f.startsWith(".github/workflows/"),
    )) {
      assert.doesNotMatch(read(file), /\b(curl|wget) .*https:\/\//, file);
    }
    const installer = read("scripts/security/install-scanners.sh");
    assert.match(installer, /--retry 5 --retry-all-errors/);
  });

  test("the security scans also run on a schedule", () => {
    const workflow = parse(read(".github/workflows/security-gates.yml"));
    assert.equal(workflow.on.schedule.length, 1);
  });
});
