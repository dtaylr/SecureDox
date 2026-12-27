"""Fire the same request N times at once, and check it had one effect.

Clients retry. A double-click, a mobile app on a flaky network, a gateway that
times out and resends: the same write arrives twice, often within
milliseconds, and often at two different API replicas. The system must apply
it once and answer every copy sensibly (the original, then "already done"),
never with a server error.

Generic on purpose. For uploads the effect is a document row; for a purchase
it would be an order or a charge, for a booking a reservation. The caller
supplies the request and the query that counts the effect:

    result = fire_concurrently(10, lambda: client.post(...))
    assert_single_effect(
        result,
        count_effects=lambda: count_rows(...),
        accepted={202},
        duplicate={409},
    )
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class Burst:
    responses: list[httpx.Response]

    @property
    def statuses(self) -> Counter[int]:
        return Counter(response.status_code for response in self.responses)


def fire_concurrently(copies: int, send: Callable[[], httpx.Response]) -> Burst:
    """Send `copies` requests released together by a barrier, one per thread."""
    barrier = threading.Barrier(copies)

    def one() -> httpx.Response:
        barrier.wait(timeout=30)
        return send()

    with ThreadPoolExecutor(max_workers=copies) as pool:
        futures = [pool.submit(one) for _ in range(copies)]
        return Burst([future.result(timeout=120) for future in futures])


def assert_single_effect(
    burst: Burst,
    *,
    count_effects: Callable[[], int],
    accepted: Collection[int],
    duplicate: Collection[int],
    effects_before: int = 0,
) -> None:
    """Exactly one copy succeeded, the rest were told it is a duplicate, one effect."""
    statuses = burst.statuses
    server_errors = {status: n for status, n in statuses.items() if status >= 500}
    assert not server_errors, f"a repeated request must never be a server error: {dict(statuses)}"
    winners = sum(n for status, n in statuses.items() if status in accepted)
    losers = sum(n for status, n in statuses.items() if status in duplicate)
    assert winners == 1, f"expected exactly one accepted copy: {dict(statuses)}"
    assert winners + losers == len(burst.responses), f"unexpected statuses: {dict(statuses)}"
    effects = count_effects() - effects_before
    assert effects == 1, f"expected one effect, found {effects}"
