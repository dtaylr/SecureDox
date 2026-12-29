"""Local object storage: what goes in comes out, and nothing escapes the root."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.errors import StorageError
from app.services.storage import InMemoryStorage, LocalStorage, StorageBackend, build_storage


@pytest.fixture(params=["local", "memory"])
def storage(request: pytest.FixtureRequest, tmp_path: Path) -> StorageBackend:
    """The double has to behave like the real one, or tests using it prove little."""
    return LocalStorage(str(tmp_path)) if request.param == "local" else InMemoryStorage()


async def test_an_object_round_trips_and_can_be_deleted_twice(storage: StorageBackend) -> None:
    await storage.put("acme/2026/a.pdf", b"one")
    await storage.put("acme/2026/a.pdf", b"two")
    assert await storage.get("acme/2026/a.pdf") == b"two"

    await storage.delete("acme/2026/a.pdf")
    await storage.delete("acme/2026/a.pdf")
    assert not await storage.exists("acme/2026/a.pdf")


async def test_a_missing_object_is_a_storage_error(storage: StorageBackend) -> None:
    with pytest.raises(StorageError, match="missing"):
        await storage.get("acme/none.pdf")


@pytest.mark.parametrize("key", ["../outside.pdf", "acme/../../outside.pdf", "/etc/passwd"])
async def test_a_key_cannot_leave_the_root(tmp_path: Path, key: str) -> None:
    root = tmp_path / "root"
    storage = LocalStorage(str(root))

    for attempt in (storage.put(key, b"x"), storage.get(key), storage.delete(key)):
        with pytest.raises(StorageError, match="outside"):
            await attempt
    assert not (tmp_path / "outside.pdf").exists()


async def test_a_write_leaves_no_partial_file_behind(tmp_path: Path) -> None:
    await LocalStorage(str(tmp_path)).put("acme/a.pdf", b"x")

    assert [path.name for path in tmp_path.rglob("*") if path.is_file()] == ["a.pdf"]


async def test_health_reports_a_root_that_cannot_be_written(tmp_path: Path) -> None:
    blocked = tmp_path / "file"
    blocked.write_bytes(b"")

    assert await LocalStorage(str(tmp_path)).health()
    assert not await LocalStorage(str(blocked)).health()


def test_an_unimplemented_backend_fails_at_startup() -> None:
    with pytest.raises(StorageError):
        build_storage("s3", "")
