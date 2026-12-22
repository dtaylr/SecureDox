"""Token verification: every way a token can be wrong must end in one 401.

`decode_token` is the only place tenant identity comes from, so each failure
mode here is an authentication bypass if it regresses.
"""

from __future__ import annotations

import time

import jwt
import pytest

from app.core.errors import UnauthorizedError
from app.core.security import (
    ROLE_ADMIN,
    ROLE_UPLOADER,
    Principal,
    decode_token,
    issue_token,
    parse_bearer,
)

SECRET = "unit-test-secret-long-enough-for-hs512-000000000000000000000000000000"
ISSUER = "securedox-unit"


def _claims(**overrides: object) -> dict[str, object]:
    now = int(time.time())
    claims: dict[str, object] = {
        "sub": "admin",
        "tenant_id": "acme-lending",
        "roles": ["admin"],
        "iss": ISSUER,
        "iat": now,
        "nbf": now,
        "exp": now + 600,
    }
    claims.update(overrides)
    return {key: value for key, value in claims.items() if value is not None}


def _token(claims: dict[str, object], *, secret: str = SECRET, algorithm: str = "HS256") -> str:
    return jwt.encode(claims, secret, algorithm=algorithm)


def test_valid_token_yields_principal_from_claims_only() -> None:
    token = issue_token(subject="admin", tenant_id="acme-lending", roles={ROLE_ADMIN})

    principal = decode_token(token)

    assert principal == Principal(
        subject="admin", tenant_id="acme-lending", roles=frozenset({ROLE_ADMIN})
    )


@pytest.mark.parametrize(
    ("case", "token"),
    [
        ("expired", lambda: _token(_claims(iat=1, nbf=1, exp=2))),
        ("wrong signing key", lambda: _token(_claims(), secret="x" * 40)),
        ("wrong issuer", lambda: _token(_claims(iss="someone-else"))),
        ("missing exp", lambda: _token(_claims(exp=None))),
        ("missing sub", lambda: _token(_claims(sub=None))),
        ("not yet valid", lambda: _token(_claims(nbf=int(time.time()) + 3600))),
        ("garbage", lambda: "not-a-jwt"),
        ("truncated signature", lambda: _token(_claims())[:-4]),
    ],
)
def test_invalid_tokens_are_rejected(case: str, token: object) -> None:
    with pytest.raises(UnauthorizedError):
        decode_token(token())  # type: ignore[operator]


@pytest.mark.parametrize("skew", [1, 5, 25])
def test_small_clock_skew_between_issuer_and_verifier_is_tolerated(skew: int) -> None:
    """Regression: nbf/iat a moment in the verifier's future gave a 401 after login."""
    ahead = int(time.time()) + skew

    principal = decode_token(_token(_claims(iat=ahead, nbf=ahead)))

    assert principal.tenant_id == "acme-lending"


def test_expiry_is_enforced_beyond_the_skew_allowance() -> None:
    now = int(time.time())
    with pytest.raises(UnauthorizedError):
        decode_token(_token(_claims(iat=now - 600, nbf=now - 600, exp=now - 31)))


def test_alg_none_is_rejected() -> None:
    """The classic bypass: an unsigned token that names its own algorithm."""
    # Deliberately forged: this test proves decode_token rejects alg=none.
    # nosemgrep: python.jwt.security.jwt-none-alg.jwt-python-none-alg
    unsigned = jwt.encode(_claims(), key="", algorithm="none")

    with pytest.raises(UnauthorizedError):
        decode_token(unsigned)


def test_algorithm_is_pinned_even_with_the_right_key() -> None:
    """A token signed HS512 with the real key must still fail: alg is not negotiable."""
    with pytest.raises(UnauthorizedError):
        decode_token(_token(_claims(), algorithm="HS512"))


@pytest.mark.parametrize("tenant", [None, "", 42])
def test_token_without_a_usable_tenant_is_rejected(tenant: object) -> None:
    claims = _claims()
    claims.pop("tenant_id")
    if tenant is not None:
        claims["tenant_id"] = tenant

    with pytest.raises(UnauthorizedError):
        decode_token(_token(claims))


@pytest.mark.parametrize("roles", [[], ["superuser"], [123], "admin"])
def test_token_without_a_known_role_is_rejected(roles: object) -> None:
    with pytest.raises(UnauthorizedError):
        decode_token(_token(_claims(roles=roles)))


def test_unknown_roles_are_dropped_not_trusted() -> None:
    principal = decode_token(_token(_claims(roles=["uploader", "superuser"])))

    assert principal.roles == frozenset({ROLE_UPLOADER})


def test_issue_token_refuses_unknown_roles() -> None:
    with pytest.raises(ValueError, match="unknown roles"):
        issue_token(subject="x", tenant_id="acme-lending", roles={"root"})


@pytest.mark.parametrize("header", [None, "", "Bearer", "Bearer   ", "Basic abc", "Token abc"])
def test_malformed_authorization_headers_are_rejected(header: str | None) -> None:
    with pytest.raises(UnauthorizedError):
        parse_bearer(header)


def test_bearer_scheme_is_case_insensitive_and_trimmed() -> None:
    assert parse_bearer("bearer  abc.def.ghi ") == "abc.def.ghi"


def test_admins_are_still_tenant_scoped() -> None:
    admin = Principal(subject="admin", tenant_id="acme-lending", roles=frozenset({ROLE_ADMIN}))

    assert admin.owns("acme-lending")
    assert not admin.owns("northwind-health")
