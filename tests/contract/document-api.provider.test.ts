import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import {
  ApiClient,
  ApiError,
  correlationId,
  documentFixtureFactory,
  waitForReviewReady,
  type AuditEvent,
  type DocumentDetail
} from "../../packages/test-framework/src/index.js";

function assertDocumentStatusShape(document: DocumentDetail): void {
  assert.equal(typeof document.id, "string");
  assert.ok(
    [
      "RECEIVED",
      "QUEUED",
      "EXTRACTING",
      "VALIDATING",
      "REVIEW_REQUIRED",
      "VALIDATED",
      "REJECTED",
      "FAILED",
      "QUARANTINED"
    ].includes(document.status),
    `Unexpected status ${document.status}`
  );
  assert.equal(typeof document.needs_manual_review, "boolean");
  assert.ok(Array.isArray(document.extracted_fields));
  assert.ok(Array.isArray(document.validation_results));
}

function assertOcrConfidenceField(document: DocumentDetail): void {
  const field = document.extracted_fields.find((item) => item.field_name === "applicant_name");
  assert.ok(field, "Expected applicant_name OCR field");
  assert.equal(typeof field.confidence, "number");
  assert.ok(field.confidence >= 0 && field.confidence <= 1);
  assert.equal(typeof field.is_pii, "boolean");
}

async function assertValidationErrorStructure(api: ApiClient, documentId: string): Promise<void> {
  await assert.rejects(
    () => api.reviewDocument(documentId, { note: "no" }),
    (error: unknown) => {
      assert.ok(error instanceof ApiError, "Expected ApiError");
      assert.equal(error.status, 422);
      assert.equal(error.code, "VALIDATION_ERROR");
      assert.ok(error.correlationId);
      assert.ok(error.details.some((detail) => detail.field === "note"));
      return true;
    }
  );
}

function assertAuditEventShape(event: AuditEvent): void {
  assert.equal(typeof event.id, "string");
  assert.equal(typeof event.action, "string");
  assert.equal(typeof event.actor, "string");
  assert.equal(typeof event.correlation_id, "string");
  assert.equal(typeof event.created_at, "string");
  assert.equal(typeof event.detail, "object");
}

export async function runProviderContractTests(): Promise<void> {
  const api = new ApiClient();
  const health = await fetch(`${api.baseUrl}/health`);
  assert.equal(health.status, 200, "SecureDox API must be running for provider verification");

  await api.login({ username: "admin", tenantId: "acme-lending" });
  const fixture = documentFixtureFactory({
    uniqueSuffix: correlationId("contract-provider")
  });
  const upload = await api.uploadDocument(fixture);
  const document = await waitForReviewReady(api, upload.id);

  assertDocumentStatusShape(document);
  assertOcrConfidenceField(document);
  await assertValidationErrorStructure(api, upload.id);

  const auditEvents = await api.listAuditLogs({ documentId: upload.id });
  assert.ok(auditEvents.length > 0, "Expected at least one audit event");
  const firstAuditEvent = auditEvents.at(0);
  assert.ok(firstAuditEvent);
  assertAuditEventShape(firstAuditEvent);
}

// --- pact verification -----------------------------------------------------
//
// The consumer test proves the pact file says what the web app needs; the
// checks above prove a few hand-picked fields. This replays every interaction
// in the pact against the live API, so a field the web app relies on cannot
// disappear or change type without failing here.

type Json = null | boolean | number | string | Json[] | { [key: string]: Json };

type PactInteraction = {
  description: string;
  response: { status: number; body: Json };
};

function jsonType(value: Json): string {
  if (value === null) return "null";
  if (Array.isArray(value)) return "array";
  return typeof value;
}

/**
 * Pact v3 style type matching. Every key in the expected body must exist in
 * the actual body with the same JSON type. Null on either side is accepted
 * (the field is nullable), but the key itself must still be present.
 */
export function shapeProblems(expected: Json, actual: Json, path = "$"): string[] {
  if (expected === null || actual === null) return [];
  if (jsonType(expected) !== jsonType(actual)) {
    return [`${path}: expected ${jsonType(expected)}, got ${jsonType(actual)}`];
  }
  if (Array.isArray(expected) && Array.isArray(actual)) {
    const [first] = expected;
    return first === undefined
      ? []
      : actual.flatMap((item, index) => shapeProblems(first, item, `${path}[${index}]`));
  }
  if (typeof expected === "object" && typeof actual === "object") {
    const live = actual as Record<string, Json>;
    return Object.entries(expected as Record<string, Json>).flatMap(([key, value]) =>
      key in live ? shapeProblems(value, live[key] as Json, `${path}.${key}`) : [`${path}.${key}: missing`]
    );
  }
  return [];
}

async function liveJson(
  baseUrl: string,
  token: string,
  path: string,
  init: RequestInit = {}
): Promise<{ status: number; body: Json }> {
  const response = await fetch(`${baseUrl}${path}`, {
    ...init,
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" }
  });
  return { status: response.status, body: (await response.json()) as Json };
}

export async function runPactVerification(): Promise<void> {
  const pact = JSON.parse(
    readFileSync(new URL("./contracts/document-api.pact.json", import.meta.url), "utf8")
  ) as { interactions: PactInteraction[] };

  const api = new ApiClient();
  const token = await api.login({ username: "admin", tenantId: "acme-lending" });
  const upload = await api.uploadDocument(
    documentFixtureFactory({ uniqueSuffix: correlationId("contract-pact") })
  );
  await waitForReviewReady(api, upload.id);

  const documentResponse = await liveJson(api.baseUrl, token, `/api/v1/documents/${upload.id}`);
  const document = documentResponse.body as { extracted_fields: Json[] };
  const field =
    document.extracted_fields.find(
      (item) => (item as Record<string, Json>).field_name === "applicant_name"
    ) ?? null;
  const audit = await liveJson(
    api.baseUrl,
    token,
    `/api/v1/audit-logs?document_id=${encodeURIComponent(upload.id)}`
  );
  // `detail` differs per action, so compare against the action the pact's
  // example describes, not whichever event the API happens to list first.
  const pactEvent = pact.interactions.find(
    (item) => item.description === "frontend expects audit event shape"
  )?.response.body as Record<string, Json> | undefined;
  const firstEvent = ((audit.body as { items: Json[] }).items.find(
    (item) => (item as Record<string, Json>).action === pactEvent?.action
  ) ?? null) as Json;
  const invalidReview = await liveJson(api.baseUrl, token, `/api/v1/documents/${upload.id}/review`, {
    method: "PATCH",
    body: JSON.stringify({ note: "no", corrections: [] })
  });

  const live: Record<string, { status: number; body: Json }> = {
    "frontend expects document status shape": documentResponse,
    "frontend expects OCR confidence field": { status: documentResponse.status, body: field },
    "frontend expects validation error structure": invalidReview,
    "frontend expects audit event shape": { status: audit.status, body: firstEvent }
  };

  const problems: string[] = [];
  for (const interaction of pact.interactions) {
    const actual = live[interaction.description];
    if (!actual) {
      problems.push(`"${interaction.description}": no provider check is wired for this interaction`);
      continue;
    }
    if (actual.status !== interaction.response.status) {
      problems.push(
        `"${interaction.description}": status ${actual.status}, pact expects ${interaction.response.status}`
      );
    }
    if (actual.body === null) {
      problems.push(`"${interaction.description}": the live API returned no matching body`);
      continue;
    }
    for (const problem of shapeProblems(interaction.response.body, actual.body)) {
      problems.push(`"${interaction.description}": ${problem}`);
    }
  }
  assert.deepEqual(problems, [], `Provider breaks the pact:\n${problems.join("\n")}`);
}

const invokedDirectly =
  process.argv[1] !== undefined && import.meta.url === pathToFileURL(process.argv[1]).href;

if (invokedDirectly) {
  await runProviderContractTests();
  await runPactVerification();
}
