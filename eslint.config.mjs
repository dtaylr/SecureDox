// ESLint flat config (ESLint 9 reads only eslint.config.*).
//
// Lints every TypeScript and JavaScript file in the workspaces, the gate and
// release scripts, and the test suites. Rules are the recommended sets only:
// the goal is catching real mistakes (unused code, unsafe any-free patterns
// TypeScript misses, accidental globals), not enforcing a style. Formatting
// stays with Prettier.
import js from "@eslint/js";
import globals from "globals";
import tseslint from "typescript-eslint";

export default tseslint.config(
  {
    ignores: [
      "**/node_modules/**",
      "**/dist/**",
      "**/dist-types/**",
      "**/build/**",
      "**/.next/**",
      "**/coverage/**",
      "**/test-results/**",
      "**/playwright-report/**",
      "reports/**",
      "tests/reports/**",
      "artifacts/**",
      ".venv/**",
      "**/*.d.ts",
    ],
  },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    languageOptions: {
      ecmaVersion: 2023,
      sourceType: "module",
      globals: { ...globals.node, ...globals.browser },
    },
    rules: {
      // `_`-prefixed names mark intentionally unused parameters and bindings.
      "@typescript-eslint/no-unused-vars": [
        "error",
        {
          argsIgnorePattern: "^_",
          varsIgnorePattern: "^_",
          caughtErrorsIgnorePattern: "^_",
        },
      ],
    },
  },
  {
    // k6 scripts run in k6's own JavaScript runtime, which injects these.
    files: ["tests/performance/k6/**/*.js", "tests/scale/k6/**/*.js"],
    languageOptions: {
      globals: { __ENV: "readonly", __VU: "readonly", __ITER: "readonly" },
    },
  },
  {
    // nginx's njs runtime injects `ngx` (shared dicts, logging).
    files: ["infra/docker/nginx/**/*.js"],
    languageOptions: {
      globals: { ngx: "readonly" },
    },
  },
  {
    // CommonJS files (e.g. the QIP TypeScript resolver) load with require().
    files: ["**/*.cjs"],
    languageOptions: { sourceType: "commonjs" },
    rules: { "@typescript-eslint/no-require-imports": "off" },
  },
);
