"""An OCR vendor that answers from a script: no network, no clock, no chance.

    vendor = ScriptedVendor([503, "timeout", extraction({"ssn": "000-00-0000"})])

Each request takes the next step. A request past the end of the script fails
the test, so an unexpected extra call is caught instead of quietly answered.
"""

from __future__ import annotations

from typing import Any

import httpx

from worker.ocr.vendor import VendorOcrAdapter

API_KEY = "scripted-vendor-key"
BASE_URL = "http://vendor.test"

#: A status code, a response, "timeout" or "refused".
Step = int | httpx.Response | str


def extraction(fields: dict[str, str | None], confidence: float = 0.95) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "fields": {
                name: {"value": value, "confidence": confidence} for name, value in fields.items()
            },
            "page_count": 2,
            "duration_ms": 150,
        },
    )


class ScriptedVendor:
    def __init__(self, script: list[Step]) -> None:
        self._script = list(script)
        self.requests: list[httpx.Request] = []

    def adapter(self) -> VendorOcrAdapter:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        return VendorOcrAdapter(base_url=BASE_URL, api_key=API_KEY, client=client)

    @property
    def finished(self) -> bool:
        return not self._script

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert self._script, f"unexpected request number {len(self.requests)} to {request.url}"
        step: Any = self._script.pop(0)
        if step == "timeout":
            raise httpx.ReadTimeout("scripted timeout", request=request)
        if step == "refused":
            raise httpx.ConnectError("scripted refusal", request=request)
        return step if isinstance(step, httpx.Response) else httpx.Response(step)
