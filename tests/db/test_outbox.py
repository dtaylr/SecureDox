"""The transactional outbox on the real stack.

The unit tests prove the ordering with doubles. This proves the migration,
the after-commit publish and the worker hand-off work together: an upload
leaves exactly one outbox row, published, for the document it created.
"""

from __future__ import annotations

import json

from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.db_client import outbox_messages_for_document
from tests.helpers.document_factory import document_fixture
from tests.helpers.retry import wait_until
from tests.helpers.wait_for_job import wait_for_review_required


def test_upload_stages_one_outbox_message_and_publishes_it(admin_api: ApiClient) -> None:
    upload = admin_api.upload_document(document_fixture(unique_suffix=correlation_id("db-outbox")))
    document_id = str(upload["id"])

    messages = wait_until(
        lambda: outbox_messages_for_document(document_id),
        lambda rows: len(rows) == 1 and rows[0]["published_at"] is not None,
        timeout_seconds=10,
        description=f"the outbox message for {document_id} to be published",
    )

    message = messages[0]
    assert message["tenant_id"] == admin_api.tenant_id
    # Same (database) clock for both; allow for a VM clock step, not minutes.
    assert abs((message["published_at"] - message["created_at"]).total_seconds()) < 30
    assert json.loads(message["payload"])["document_id"] == document_id
    # The worker received the job: the document moved on through the pipeline.
    wait_for_review_required(admin_api, document_id)
