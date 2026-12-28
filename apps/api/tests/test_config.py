"""Deployed environments must not start with a signing key anyone can read here."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Environment, Settings

PUBLIC_DEFAULT = "local-dev-only-not-a-real-secret"


def _settings(env: Environment, secret: str) -> Settings:
    return Settings(_env_file=None, securedox_env=env, auth_jwt_secret=secret)  # type: ignore[call-arg]


@pytest.mark.parametrize("env", ["staging", "production"])
@pytest.mark.parametrize(
    "secret",
    [
        PUBLIC_DEFAULT,
        f" {PUBLIC_DEFAULT} ",
        "replace-me-with-a-local-minikube-secret",
        "too-short",
        "",
    ],
)
def test_deployed_environment_refuses_a_guessable_signing_key(
    env: Environment, secret: str
) -> None:
    with pytest.raises(ValidationError, match="AUTH_JWT_SECRET must be a private value") as error:
        _settings(env, secret)
    # The message goes to startup logs, so it must not repeat the key.
    assert not secret or secret not in str(error.value)


@pytest.mark.parametrize("env", ["staging", "production"])
def test_deployed_environment_refuses_an_unset_signing_key(
    env: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AUTH_JWT_SECRET")
    with pytest.raises(ValidationError, match="AUTH_JWT_SECRET"):
        Settings(_env_file=None, securedox_env=env)  # type: ignore[call-arg]


@pytest.mark.parametrize("env", ["staging", "production"])
def test_deployed_environment_starts_with_a_private_key(env: Environment) -> None:
    assert _settings(env, "k" * 32).securedox_env == env


@pytest.mark.parametrize("env", ["local", "ci"])
def test_local_and_ci_keep_the_default(env: Environment) -> None:
    assert _settings(env, PUBLIC_DEFAULT).auth_jwt_secret == PUBLIC_DEFAULT
