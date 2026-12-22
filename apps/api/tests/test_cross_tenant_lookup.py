"""Cross-tenant document lookups: invisible to the caller, visible to on-call.

Evidence for the `tenant_isolation` risk area. The caller always gets
NotFound; only a miss that is really another tenant's document increments
security_access_denied_total{reason="cross_tenant"}, which pages through the
CrossTenantAccessAttempt alert.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.errors import NotFoundError
from app.services.documents import DocumentRepository
from securedox_observability import metrics


def _rows(value: object) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _cross_tenant_count() -> float:
    value = metrics.REGISTRY.get_sample_value(
        "security_access_denied_total", {"reason": "cross_tenant"}
    )
    return value or 0.0


async def test_another_tenants_document_is_not_found_and_counted(session: MagicMock) -> None:
    # The scoped lookup misses; the owner lookup finds another tenant.
    session.execute = AsyncMock(side_effect=[_rows(None), _rows("northwind-health")])
    before = _cross_tenant_count()

    with pytest.raises(NotFoundError):
        await DocumentRepository(session).get(uuid.uuid4(), tenant_id="acme-lending")

    assert _cross_tenant_count() == before + 1


async def test_a_document_that_does_not_exist_is_not_found_and_not_counted(
    session: MagicMock,
) -> None:
    session.execute = AsyncMock(side_effect=[_rows(None), _rows(None)])
    before = _cross_tenant_count()

    with pytest.raises(NotFoundError):
        await DocumentRepository(session).get(uuid.uuid4(), tenant_id="acme-lending")

    assert _cross_tenant_count() == before
    # The owner lookup runs on every miss, so timing cannot tell the two apart.
    assert session.execute.await_count == 2


async def test_an_owned_document_is_returned_without_an_owner_lookup(session: MagicMock) -> None:
    document = SimpleNamespace(id=uuid.uuid4(), tenant_id="acme-lending")
    session.execute = AsyncMock(return_value=_rows(document))
    before = _cross_tenant_count()

    found = await DocumentRepository(session).get(document.id, tenant_id="acme-lending")

    assert found is document
    assert session.execute.await_count == 1
    assert _cross_tenant_count() == before
