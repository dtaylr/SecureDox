-- Production-like data volume for the scale profile (make seed-volume).
--
-- An empty database hides the queries that only go wrong at volume: the
-- planner picks a sequential scan, an index is missing, a tenant with most
-- of the rows is slow. This adds 50 tenants and :rows documents (default
-- 200000) with a skewed spread, as real tenants have: the largest tenant
-- holds about a quarter of the rows, the smallest about a thousand.
--
-- Every seeded document is in a terminal status, so the worker never picks
-- them up and the stuck-document gauge stays at zero. Re-running is safe:
-- tenants and documents are keyed deterministically and conflicts are skipped.
--
--   psql -v rows=200000 -f infra/docker/seed-volume.sql

\set ON_ERROR_STOP on
\if :{?rows}
\else
  \set rows 200000
\endif

SELECT setseed(0.42);

INSERT INTO tenants (id, name)
SELECT format('vol-tenant-%s', lpad(t::text, 3, '0')), format('Volume Tenant %s', t)
FROM generate_series(1, 50) AS t
ON CONFLICT (id) DO NOTHING;

INSERT INTO documents (
  id, tenant_id, document_type, status, original_filename, mime_type,
  size_bytes, checksum_sha256, storage_key, correlation_id, attempts,
  created_at, updated_at, processed_at
)
SELECT
  md5('vol-doc-' || i)::uuid,
  -- power(u, 3) piles the rows onto the low tenant numbers: a long tail.
  format('vol-tenant-%s', lpad(least(50, 1 + floor(50 * power(random(), 3)))::int::text, 3, '0')),
  (ARRAY['LOAN', 'INSURANCE', 'MEDICAL', 'ONBOARDING'])[1 + (i % 4)]::document_type,
  CASE
    WHEN r < 0.85 THEN 'VALIDATED'
    WHEN r < 0.95 THEN 'REVIEW_REQUIRED'
    WHEN r < 0.99 THEN 'REJECTED'
    ELSE 'FAILED'
  END::document_status,
  format('volume-%s.pdf', i),
  'application/pdf',
  20000 + (i % 500000),
  encode(sha256(convert_to('vol-doc-' || i, 'UTF8')), 'hex'),
  format('volume/%s.pdf', i),
  format('vol-%s', i),
  1,
  created,
  created + interval '40 seconds',
  created + interval '40 seconds'
FROM (
  SELECT i, random() AS r, now() - (random() * interval '365 days') AS created
  FROM generate_series(1, :rows) AS i
) AS rows
ON CONFLICT DO NOTHING;

ANALYZE tenants;
ANALYZE documents;

SELECT sum(per_tenant) AS volume_documents,
       count(*) AS volume_tenants,
       max(per_tenant) AS largest_tenant,
       min(per_tenant) AS smallest_tenant
FROM (
  SELECT tenant_id, count(*) AS per_tenant
  FROM documents WHERE tenant_id LIKE 'vol-tenant-%'
  GROUP BY tenant_id
) AS spread;
