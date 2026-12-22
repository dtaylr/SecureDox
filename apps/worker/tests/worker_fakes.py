"""Test doubles shared by the worker unit tests (imported, unlike conftest)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.services.queue import build_job
from securedox_shared import DocumentType, IntakeJob


def make_job(*, attempt: int = 1, age: timedelta = timedelta(0)) -> IntakeJob:
    job = build_job(
        document_id=uuid.uuid4(),
        tenant_id="acme-lending",
        document_type=DocumentType.LOAN,
        storage_key="acme-lending/doc.pdf",
        mime_type="application/pdf",
        checksum_sha256="b" * 64,
        correlation_id="unit-correlation-0001",
        attempt=attempt,
    )
    return job.model_copy(update={"enqueued_at": datetime.now(UTC) - age})


class FakeProcessor:
    """Raises or returns whatever the test scripts, recording each job seen."""

    def __init__(self) -> None:
        self.seen: list[IntakeJob] = []
        self.outcome: Any = None
        self.error: BaseException | None = None

    async def process(self, _session: object, job: IntakeJob) -> Any:
        self.seen.append(job)
        if self.error is not None:
            raise self.error
        return self.outcome
