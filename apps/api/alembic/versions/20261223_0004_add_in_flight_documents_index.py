"""Indexes for production volume: in-flight documents, and a tenant's newest page.

Measured on the scale profile with 200,000 documents across 50 tenants
(make seed-volume, 2026-12-23):

* The worker asks "which documents have been in a non-terminal status for too
  long?" every minute, across all tenants. The only status index led with
  tenant_id. A partial index holds only in-flight rows, which stay few even
  when the table holds millions.
* The documents list (newest first, no filter) had no index in its order, so
  Postgres walked the global created_at index and discarded other tenants'
  rows: 21,628 rows read for the smallest tenant's first page, 19-20 ms, and
  growing with the whole table, not with the tenant. An index on
  (tenant_id, created_at DESC, id DESC) reads exactly the page.

Revision ID: 0005_in_flight_documents_index
Revises: 0004_outbox_messages
Created: 2026-12-23 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_in_flight_documents_index"
down_revision: str | None = "0004_outbox_messages"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

IN_FLIGHT = "status IN ('RECEIVED', 'QUEUED', 'EXTRACTING', 'VALIDATING')"


def upgrade() -> None:
    # CONCURRENTLY: a plain CREATE INDEX blocks every write to documents until
    # it finishes, which on a live table means uploads stall. It cannot run
    # inside a transaction, hence the autocommit block.
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_documents_in_flight_updated",
            "documents",
            ["updated_at"],
            postgresql_where=sa.text(IN_FLIGHT),
            postgresql_concurrently=True,
            if_not_exists=True,
        )
        op.create_index(
            "ix_documents_tenant_created_id",
            "documents",
            ["tenant_id", sa.text("created_at DESC"), sa.text("id DESC")],
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_documents_tenant_created_id",
            table_name="documents",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.drop_index(
            "ix_documents_in_flight_updated",
            table_name="documents",
            postgresql_concurrently=True,
            if_exists=True,
        )
