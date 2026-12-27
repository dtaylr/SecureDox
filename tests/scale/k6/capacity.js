// One step of the capacity search: uploads at a fixed arrival rate through
// nginx (the scale profile), for a fixed time. tests/scale/capacity.sh runs it
// at rising rates and decides where the ceiling is.
//
//   RATE=40 DURATION=60s LB_URL=http://localhost:8080 SUMMARY_PATH=... k6 run capacity.js
//
// Constant arrival rate, not a fixed number of users: when the API slows down,
// k6 keeps starting requests on schedule (up to maxVUs), so latency and
// dropped iterations show the overload instead of the load quietly easing off.
import http from "k6/http";
import { Counter, Rate, Trend } from "k6/metrics";

const LB = __ENV.LB_URL || "http://localhost:8080";
const RATE = Number(__ENV.RATE || 10);
const DURATION = __ENV.DURATION || "60s";

export const options = {
  scenarios: {
    uploads: {
      executor: "constant-arrival-rate",
      rate: RATE,
      timeUnit: "1s",
      duration: DURATION,
      preAllocatedVUs: Math.max(10, RATE),
      maxVUs: Math.max(40, RATE * 4),
    },
  },
  summaryTrendStats: ["avg", "p(50)", "p(95)", "p(99)", "max"],
};

const latency = new Trend("upload_latency_ms", true);
const errors = new Rate("upload_errors");
const byStatus = {
  202: new Counter("status_202"),
  429: new Counter("status_429"),
  503: new Counter("status_503"),
};
const otherStatus = new Counter("status_other");

const FIXTURE = JSON.stringify({
  fields: {
    applicant_name: "Jordan Rivera",
    ssn: "000-00-0000",
    loan_amount: "$45,000.00",
    application_date: "2026-01-15",
    employer: "Contoso Manufacturing",
  },
  confidences: {
    applicant_name: 0.95,
    ssn: 0.95,
    loan_amount: 0.95,
    application_date: 0.95,
    employer: 0.95,
  },
});

export function setup() {
  const response = http.post(
    `${LB}/api/v1/auth/login`,
    JSON.stringify({
      username: "admin",
      password: "securedox-demo",
      tenant_id: "acme-lending",
    }),
    { headers: { "Content-Type": "application/json" } },
  );
  if (response.status !== 200)
    throw new Error(`login failed: ${response.status}`);
  return { token: response.json("access_token") };
}

export default function (data) {
  // Unique bytes per request, or the dedupe check answers 409.
  const suffix = `cap-${RATE}-${__VU}-${__ITER}-${Date.now()}`;
  const body = `%PDF-1.4\n% SecureDox capacity ${suffix}\nSECUREDOX-FIXTURE:${FIXTURE}\n%%EOF\n`;
  const response = http.post(
    `${LB}/api/v1/documents`,
    {
      document_type: "LOAN",
      file: http.file(body, `${suffix}.pdf`, "application/pdf"),
    },
    {
      headers: { Authorization: `Bearer ${data.token}` },
      tags: { name: "upload" },
      timeout: "30s",
    },
  );
  latency.add(response.timings.duration);
  errors.add(response.status !== 202);
  (byStatus[response.status] || otherStatus).add(1);
}

function count(data, name) {
  return data.metrics[name] ? data.metrics[name].values.count : 0;
}

export function handleSummary(data) {
  const trend = data.metrics.upload_latency_ms;
  const sent = count(data, "iterations");
  const dropped = count(data, "dropped_iterations");
  const seconds = data.state.testRunDurationMs / 1000;
  const summary = {
    target_rps: RATE,
    duration: DURATION,
    requests: sent,
    achieved_rps: Math.round((sent / seconds) * 100) / 100,
    dropped_iterations: dropped,
    dropped_percent:
      Math.round((dropped / Math.max(1, sent + dropped)) * 10000) / 100,
    p50_ms: trend ? Math.round(trend.values["p(50)"]) : null,
    p95_ms: trend ? Math.round(trend.values["p(95)"]) : null,
    p99_ms: trend ? Math.round(trend.values["p(99)"]) : null,
    error_percent: data.metrics.upload_errors
      ? Math.round(data.metrics.upload_errors.values.rate * 10000) / 100
      : null,
    status: {
      202: count(data, "status_202"),
      429: count(data, "status_429"),
      503: count(data, "status_503"),
      other: count(data, "status_other"),
    },
  };
  return {
    [__ENV.SUMMARY_PATH || "reports/capacity-step.json"]:
      JSON.stringify(summary) + "\n",
    stdout: `rate ${RATE}/s: achieved ${summary.achieved_rps}/s, p95 ${summary.p95_ms} ms, errors ${summary.error_percent}%, dropped ${summary.dropped_percent}%\n`,
  };
}
