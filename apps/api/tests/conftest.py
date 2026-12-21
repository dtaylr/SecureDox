"""Shared fixtures for API unit tests.

These tests need no running stack: no database, no Redis, no network. Anything
that would touch one is replaced by an in-memory double or a mock session.
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import get_settings


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the auth settings and rebuild the cached Settings for each test."""
    monkeypatch.setenv(
        "AUTH_JWT_SECRET", "unit-test-secret-long-enough-for-hs512-000000000000000000000000000000"
    )
    monkeypatch.setenv("AUTH_JWT_ISSUER", "securedox-unit")
    monkeypatch.setenv("AUTH_JWT_ALGORITHM", "HS256")
    monkeypatch.setenv("AUTH_TOKEN_TTL_SECONDS", "3600")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def session() -> MagicMock:
    """An AsyncSession stand-in that records adds and never touches a database."""
    fake = MagicMock(name="AsyncSession")
    fake.info = {}
    fake.added = []
    fake.add.side_effect = fake.added.append
    fake.flush = AsyncMock()
    fake.commit = AsyncMock()
    fake.rollback = AsyncMock()
    fake.get = AsyncMock(return_value=None)
    no_rows = MagicMock()
    no_rows.scalar_one_or_none.return_value = None
    fake.execute = AsyncMock(return_value=no_rows)
    return fake
