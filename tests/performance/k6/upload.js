// Upload latency and error rate against the running API.
//
//   PROFILE=smoke  3 virtual users for 20 s: every PR that touches the runtime
//   PROFILE=load   10 virtual users for 2 min: the release lane
//
// Writes reports/performance-summary.json, which the merge gate's
// performance_regression area and the release scorecard compare against
// release_thresholds in security/policies/risk-model.yml. Thresholds live
// there, not here, so one file decides what "too slow" means.
import http from "k6/http";
import { check } from "k6";
import { Counter, Rate, Trend } from "k6/metrics";

const API = __ENV.API_BASE_URL || "http://localhost:8000";
const PROFILES = {
  smoke: { vus: 3, duration: "20s" },
  load: { vus: 10, duration: "2m" },
};
const profile = PROFILES[__ENV.PROFILE || "smoke"];
if (!profile) throw new Error(`unknown PROFILE ${__ENV.PROFILE}; use smoke or load`);

export const options = { ...profile, summaryTrendStats: ["avg", "p(50)", "p(95)", "p(99)", "max"] };

const uploadLatency = new Trend("upload_latency_ms", true);
const uploadErrors = new Rate("upload_errors");
const uploadRequests = new Counter("upload_requests");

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
    `${API}/api/v1/auth/login`,
    JSON.stringify({ username: "admin", password: "securedox-demo", tenant_id: "acme-lending" }),
    { headers: { "Content-Type": "application/json" } }
  );
  if (response.status !== 200) throw new Error(`login failed: ${response.status}`);
  return { token: response.json("access_token") };
}

export default function (data) {
  // Unique bytes per request, or the dedupe check answers 409 instead of
  // exercising the full intake path.
  const suffix = `${__VU}-${__ITER}-${Date.now()}`;
  const body = `%PDF-1.4\n% SecureDox k6 ${suffix}\nSECUREDOX-FIXTURE:${FIXTURE}\n%%EOF\n`;
  const response = http.post(
    `${API}/api/v1/documents`,
    {
      document_type: "LOAN",
      file: http.file(body, `k6-${suffix}.pdf`, "application/pdf"),
    },
    { headers: { Authorization: `Bearer ${data.token}` }, tags: { name: "upload" } }
  );
  const ok = check(response, { "upload accepted (202)": (r) => r.status === 202 });
  uploadErrors.add(!ok);
  uploadRequests.add(1);
  uploadLatency.add(response.timings.duration);
}

export function handleSummary(data) {
  const latency = data.metrics.upload_latency_ms;
  const errors = data.metrics.upload_errors;
  const summary = {
    profile: __ENV.PROFILE || "smoke",
    requests: data.metrics.upload_requests ? data.metrics.upload_requests.values.count : 0,
    p95UploadLatencyMs: latency ? Math.round(latency.values["p(95)"] * 100) / 100 : null,
    p99UploadLatencyMs: latency ? Math.round(latency.values["p(99)"] * 100) / 100 : null,
    errorRatePercent: errors ? Math.round(errors.values.rate * 10000) / 100 : null,
    generatedAt: new Date().toISOString(),
  };
  const output = __ENV.SUMMARY_PATH || "reports/performance-summary.json";
  return {
    [output]: JSON.stringify(summary, null, 2) + "\n",
    stdout: `upload p95 ${summary.p95UploadLatencyMs} ms, error rate ${summary.errorRatePercent}%\n`,
  };
}
