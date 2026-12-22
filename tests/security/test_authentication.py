"""Authentication and role checks against the running API.

The unit tests in apps/api/tests prove `decode_token` in isolation. These prove
the deployed routes actually use it: a forged, expired or unsigned token must
get the same generic 401 as no token at all, and each role reaches only its
own routes.
"""

from __future__ import annotations

import base64
import json
import os
import time

import httpx
import jwt
import pytest

from tests.helpers.api_client import ApiClient
from tests.helpers.document_factory import document_fixture
from tests.helpers.user_factory import test_user

# The stack under test runs with .env.example's values (CI copies it to .env).
STACK_SECRET = os.getenv("AUTH_JWT_SECRET", "local-dev-only-not-a-real-secret")
STACK_ISSUER = os.getenv("AUTH_JWT_ISSUER", "securedox-local")


def _claims(**overrides: object) -> dict[str, object]:
    now = int(time.time())
    claims: dict[str, object] = {
        "sub": "admin",
        "tenant_id": "acme-lending",
        "roles": ["admin"],
        "iss": STACK_ISSUER,
        "iat": now,
        "nbf": now,
        "exp": now + 600,
    }
    claims.update(overrides)
    return claims


def _get_documents(api: ApiClient, token: str | None, *, scheme: str = "Bearer") -> httpx.Response:
    # strip(): an empty scheme sends the bare token, not a leading space.
    headers = {"Authorization": f"{scheme} {token}".strip()} if token is not None else {}
    return httpx.get(f"{api.base_url}/api/v1/documents", headers=headers, timeout=10)


def _assert_generic_401(response: httpx.Response) -> None:
    assert response.status_code == 401
    body = response.json()
    assert body["error"]["code"] == "UNAUTHORIZED"
    # One generic answer for every failure: nothing says which check tripped.
    text = json.dumps(body).lower()
    for leak in ("signature", "issuer", "algorithm", "decode", "nbf", "exp claim"):
        assert leak not in text, f"401 body leaks {leak!r}: {text}"


def test_unauthenticated_user_cannot_upload(api_client: ApiClient) -> None:
    response = api_client.unauthenticated_upload(document_fixture())

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


def test_token_with_a_tampered_tenant_claim_is_rejected(api_client: ApiClient) -> None:
    """Swap the tenant in a genuine token's payload and keep its signature."""
    genuine = ApiClient(base_url=api_client.base_url).login(test_user("admin"))
    header, payload, signature = genuine.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["tenant_id"] = "northwind-health"
    forged_payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()

    _assert_generic_401(_get_documents(api_client, f"{header}.{forged_payload}.{signature}"))


def test_unsigned_alg_none_token_is_rejected(api_client: ApiClient) -> None:
    # Deliberately forged: this test proves the API rejects alg=none.
    # nosemgrep: python.jwt.security.jwt-none-alg.jwt-python-none-alg
    unsigned = jwt.encode(_claims(), key="", algorithm="none")

    _assert_generic_401(_get_documents(api_client, unsigned))


def test_token_signed_with_another_key_is_rejected(api_client: ApiClient) -> None:
    # Deliberately forged: an attacker's key, not a real secret. The API must reject it.
    # nosemgrep: python.jwt.security.jwt-hardcode.jwt-python-hardcoded-secret
    forged = jwt.encode(_claims(), "attacker-controlled-key-" + "x" * 32, algorithm="HS256")

    _assert_generic_401(_get_documents(api_client, forged))


def test_expired_token_is_rejected(api_client: ApiClient) -> None:
    expired = jwt.encode(
        _claims(
            iat=int(time.time()) - 7200, nbf=int(time.time()) - 7200, exp=int(time.time()) - 60
        ),
        STACK_SECRET,
        algorithm="HS256",
    )

    _assert_generic_401(_get_documents(api_client, expired))


def test_token_from_another_issuer_is_rejected(api_client: ApiClient) -> None:
    other = jwt.encode(_claims(iss="some-other-idp"), STACK_SECRET, algorithm="HS256")

    _assert_generic_401(_get_documents(api_client, other))


@pytest.mark.parametrize("scheme", ["Basic", "Token", ""])
def test_non_bearer_authorization_is_rejected(api_client: ApiClient, scheme: str) -> None:
    token = ApiClient(base_url=api_client.base_url).login(test_user("admin"))

    _assert_generic_401(_get_documents(api_client, token, scheme=scheme))


def test_login_gives_one_error_for_unknown_user_and_wrong_password(api_client: ApiClient) -> None:
    def attempt(username: str, password: str) -> httpx.Response:
        return httpx.post(
            f"{api_client.base_url}/api/v1/auth/login",
            json={"username": username, "password": password, "tenant_id": "acme-lending"},
            timeout=10,
        )

    wrong_password = attempt("admin", "not-the-password")
    unknown_user = attempt("mallory", "not-the-password")

    assert wrong_password.status_code == unknown_user.status_code == 401
    assert wrong_password.json()["error"]["message"] == unknown_user.json()["error"]["message"]


# --- role gates -------------------------------------------------------------


def _as(api_client: ApiClient, role: str) -> dict[str, str]:
    token = ApiClient(base_url=api_client.base_url).login(test_user(role))  # type: ignore[arg-type]
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    ("role", "method", "path"),
    [
        ("uploader", "GET", "/api/v1/audit-logs"),
        ("uploader", "GET", "/api/v1/admin/status"),
        ("reviewer", "GET", "/api/v1/admin/status"),
        ("uploader", "POST", "/api/v1/documents/00000000-0000-4000-8000-000000000000/submit"),
        ("uploader", "PATCH", "/api/v1/documents/00000000-0000-4000-8000-000000000000/review"),
        ("uploader", "GET", "/api/v1/documents/00000000-0000-4000-8000-000000000000/content"),
    ],
)
def test_roles_cannot_reach_routes_above_them(
    api_client: ApiClient, role: str, method: str, path: str
) -> None:
    response = httpx.request(
        method, f"{api_client.base_url}{path}", headers=_as(api_client, role), json={}, timeout=10
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


def test_reviewer_cannot_upload(api_client: ApiClient) -> None:
    fixture = document_fixture()
    response = httpx.post(
        f"{api_client.base_url}/api/v1/documents",
        data={"document_type": fixture.document_type},
        files={"file": (fixture.filename, fixture.content, fixture.mime_type)},
        headers=_as(api_client, "reviewer"),
        timeout=20,
    )

    assert response.status_code == 403
