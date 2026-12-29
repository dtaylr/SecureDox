"""A tenant of its own for each test, so no test can see another test's data.

The product keeps tenants apart, and the tests use that: documents, duplicate
detection, lists and audit logs are all scoped to a tenant. Tests with their
own tenant can run in any order, in parallel shards, or again on a stack that
was not reset.

Nothing is deleted afterwards. Audit rows are append-only in the database (a
trigger rejects DELETE) and they hold a foreign key to the tenant, so a tenant
with history cannot be removed. The rows go when the stack's volume does
(`make down`, and at the end of every CI job).
"""

from __future__ import annotations

import re
import uuid

from tests.helpers.db_client import db_connection


def tenant_slug(label: str, unique: str) -> str:
    """A valid tenant id (lowercase, at most 64 characters) that names its test."""
    readable = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:40].strip("-")
    return f"test-{readable or 'tenant'}-{unique}"


def create_tenant(label: str) -> str:
    tenant_id = tenant_slug(label, uuid.uuid4().hex[:12])
    with db_connection() as connection:
        connection.execute(
            "insert into tenants (id, name, is_active, max_upload_bytes) values (%s, %s, true, %s)",
            (tenant_id, f"Test tenant: {label}"[:200], 10 * 1024 * 1024),
        )
    return tenant_id
