"""The same upload, sent 10 times at once through two API replicas, has one effect.

Phase 0's single-replica probe found 9 x 500 and 1 x 202 (the unique
constraint caught the race; the API reported it as a crash and left the
losers' bytes in storage). Across two replicas the race is wider still.
"""

from __future__ import annotations

import hashlib

from tests.helpers.api_client import ApiClient
from tests.helpers.correlation import correlation_id
from tests.helpers.document_factory import document_fixture
from tests.helpers.idempotency import assert_single_effect, fire_concurrently
from tests.scale import topology

COPIES = 10


def _stored_objects() -> int:
    container = topology.containers("api")[0]
    out = topology.docker(
        "exec", container, "sh", "-c", "find /var/lib/securedox/storage -type f | wc -l"
    )
    return int(out.strip())


def test_identical_uploads_racing_across_replicas_have_one_effect(lb: ApiClient) -> None:
    fixture = document_fixture(unique_suffix=correlation_id("scale-idem"))
    digest = hashlib.sha256(fixture.content).hexdigest()

    def documents_with_this_content() -> int:
        return int(
            topology.psql(
                "select count(*) from documents "  # noqa: S608 - server-issued ids and digests, not user input
                f"where tenant_id = 'acme-lending' and checksum_sha256 = '{digest}'"
            )
        )

    objects_before = _stored_objects()
    burst = fire_concurrently(COPIES, lambda: lb.upload_document_response(fixture))

    assert_single_effect(
        burst,
        count_effects=documents_with_this_content,
        accepted={202},
        duplicate={409},
    )
    assert _stored_objects() - objects_before == 1, "losing copies must not leave bytes behind"
