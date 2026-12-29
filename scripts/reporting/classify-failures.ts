// Why a test failed: the environment, the test itself, or the product.
//
// Read from the failure message alone, by the ordered rules below. It is a
// first guess that says who should look first. It decides nothing: a failure
// put down to the environment still fails its gate. A message no rule knows is
// "unclassified", never guessed.

export type Category =
  | "environment"
  | "test data"
  | "test code"
  | "timing"
  | "flaky"
  | "product"
  | "unclassified";

export const NEXT_STEP: Record<Category, string> = {
  environment: "Read the stack logs. Run again once every service is healthy.",
  "test data": "Give the test its own tenant or its own document.",
  "test code": "Fix the test, its fixture or its import.",
  timing:
    "Look at the service logs for that moment: a slow stack and a stuck job look the same here.",
  flaky: "Failed, then passed on a retry. Find the race before it blocks.",
  product: "Treat as a regression until shown otherwise.",
  unclassified: "Read the failure, then add a rule for it.",
};

// First match wins. Specific causes come before "an assertion failed", which
// nearly every message also says.
const RULES: [Category, RegExp][] = [
  [
    "environment",
    /connection refused|ECONNREFUSED|ERR_CONNECTION_|ConnectError|connection reset|ECONNRESET|EAI_AGAIN|ENOTFOUND|name or service not known|server error '50[234]|docker daemon|docker is not installed|no space left|executable doesn't exist|is not running|psycopg\.OperationalError/i,
  ],
  [
    "test data",
    /DUPLICATE_DOCUMENT|UniqueViolation|ForeignKeyViolation|duplicate key value/,
  ],
  [
    "test code",
    /ModuleNotFoundError|ImportError|SyntaxError|NameError|ReferenceError|fixture '[^']*' not found|strict mode violation/,
  ],
  [
    "timing",
    /timed out waiting for|ReadTimeout|TimeoutError|Test timeout of|timeout \d+ms exceeded|Timeout: \d+ms/i,
  ],
  ["product", /AssertionError|^assert |\bexpect\(/m],
];

export function classify(message: string, state: string): Category {
  if (state === "flaky") return "flaky";
  return (
    RULES.find(([, pattern]) => pattern.test(message))?.[0] ?? "unclassified"
  );
}

/** A test skipped because its stack was down did not pass: it never ran. */
export function blockedByEnvironment(state: string, message: string): boolean {
  return state === "skipped" && /is not running|not installed/.test(message);
}

/** Containers `docker compose ps` reports as anything but healthy. */
export function unhealthyServices(ps: string): string[] {
  return ps
    .split("\n")
    .filter((line) => /\((unhealthy)\)|Restarting|Exited|\bDead\b/.test(line))
    .map((line) => line.trim().split(/\s+/)[0] ?? "")
    .filter(Boolean);
}
