"""Tenant-scoped audit log endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import and_, or_, select

from app.api.deps import SessionDep, require_roles
from app.core.security import ROLE_ADMIN, ROLE_REVIEWER, Principal
from app.models import AuditEvent
from app.schemas.audit import AuditEventOut
from app.schemas.common import Page, PageMeta
from app.services.documents import Cursor
from securedox_shared import AuditAction

router = APIRouter(prefix="/audit-logs", tags=["audit"])


@router.get("", response_model=Page[AuditEventOut], summary="List tenant audit events")
async def list_audit_logs(
    principal: Annotated[Principal, require_roles(ROLE_REVIEWER, ROLE_ADMIN)],
    session: SessionDep,
    document_id: Annotated[uuid.UUID | None, Query()] = None,
    action: Annotated[AuditAction | None, Query()] = None,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Page[AuditEventOut]:
    """A page of the caller's tenant's audit rows, newest first."""
    stmt = select(AuditEvent).where(AuditEvent.tenant_id == principal.tenant_id)
    if document_id is not None:
        stmt = stmt.where(AuditEvent.document_id == document_id)
    if action is not None:
        stmt = stmt.where(AuditEvent.action == action)
    if cursor is not None:
        after = Cursor.decode(cursor)
        stmt = stmt.where(
            or_(
                AuditEvent.created_at < after.created_at,
                and_(AuditEvent.created_at == after.created_at, AuditEvent.id < after.row_id),
            )
        )
    # One row past the page answers "is there more?" without a count.
    stmt = stmt.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(limit + 1)

    rows = list((await session.execute(stmt)).scalars().all())
    events, has_more = rows[:limit], len(rows) > limit
    next_cursor = (
        Cursor(created_at=events[-1].created_at, row_id=events[-1].id).encode()
        if has_more
        else None
    )
    return Page[AuditEventOut](
        items=[AuditEventOut.model_validate(event) for event in events],
        meta=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
    )
