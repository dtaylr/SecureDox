"""Transactional outbox for intake jobs.

The API used to push the job to Redis inside the request transaction. Redis is
not part of that transaction, so the worker could pop the job before the
document row committed, find nothing, and drop or retry it. This table closes
that gap: the job is written here in the same transaction as the document, so
the row and the job commit or roll back together, and it is published to Redis
only after the commit.

Publishing happens twice over, on purpose:

1. Immediately after the commit, by the API request that staged it.
2. By the worker's relay, for any row still unpublished after a grace period,
   because Redis was down or the API died between commit and publish.

Delivery is therefore at-least-once, which the worker already tolerates.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import (
    UUID as PgUUID,  # noqa: N811 - conventional alias for the dialect type
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, uuid_pk


class OutboxMessage(Base):
    """One queue message waiting to be published, or already published."""

    __tablename__ = "outbox_messages"
    __table_args__ = (
        # The relay scans only unpublished rows, oldest first.
        Index(
            "ix_outbox_messages_pending",
            "created_at",
            postgresql_where=text("published_at IS NULL"),
        ),
        Index("ix_outbox_messages_document", "document_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    #: No FK to documents: the row is a delivery record, and the worker's
    #: stale-message handling already covers a job whose document is gone.
    document_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    queue_name: Mapped[str] = mapped_column(String(128), nullable=False)
    #: The IntakeJob JSON, validated when staged.
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    publish_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
