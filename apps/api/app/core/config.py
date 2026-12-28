"""Typed application settings.

Everything the API needs comes from the environment (12-factor). The defaults
here are safe for local development only — every deployed environment injects
real values through Terraform-managed secrets.
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import Field, PostgresDsn, RedisDsn, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Environment = Literal["local", "ci", "staging", "production"]
OcrProvider = Literal["mock", "tesseract", "vendor"]

#: Signing keys published in this repository. Anyone can forge a token with one.
_PUBLIC_JWT_SECRETS = (
    "local-dev-only-not-a-real-secret",
    "replace-me-with-a-local-minikube-secret",
)
_MIN_JWT_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        # Validation errors reach startup logs, and the input holds secrets.
        hide_input_in_errors=True,
    )

    # --- core ---
    securedox_env: Environment = "local"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"
    service_name: str = "securedox-api"
    service_version: str = "0.1.0"

    # --- datastores ---
    database_url: PostgresDsn = Field(
        default=PostgresDsn(
            "postgresql+asyncpg://securedox:securedox_local_pw@localhost:5432/securedox"
        )
    )
    db_pool_size: int = 10
    db_max_overflow: int = 5
    db_statement_timeout_ms: int = 5_000
    #: Postgres ends a session that sits idle inside a transaction this long,
    #: which releases its row locks. Without it, a client that loses the
    #: network mid-transaction (half-open TCP) keeps its locks until TCP
    #: keepalive gives up, which is hours by default, and a later migration's
    #: ALTER TABLE queues behind it, then every query behind that. 0 leaves the
    #: server default (off). Compose sets 15 s for the worker (no I/O inside a
    #: transaction) and 60 s for the API (intake writes storage mid-transaction).
    db_idle_in_transaction_timeout_ms: int = Field(default=0, ge=0)

    redis_url: RedisDsn = Field(default=RedisDsn("redis://localhost:6379/0"))
    #: Upper bound on any one Redis command (see app.services.queue.connect_redis).
    redis_socket_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    queue_name: str = "securedox:intake"
    #: Load shedding. When this many jobs are already waiting, new uploads get
    #: 503 + Retry-After instead of growing the backlog without bound. 0 turns
    #: shedding off. Size it from drain rate x the longest acceptable wait.
    intake_max_backlog: int = Field(default=5_000, ge=0)
    intake_retry_after_seconds: int = Field(default=30, ge=1, le=3600)

    # --- http ---
    api_host: str = "0.0.0.0"  # noqa: S104 — bound inside a container network
    api_port: int = 8000
    # NoDecode: pydantic-settings JSON-decodes complex fields inside the env
    # source, before any field_validator runs, so a plain comma-separated
    # value raised SettingsError instead of reaching _split_csv below.
    api_cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000"]
    )
    request_timeout_seconds: int = 30

    # --- auth ---
    auth_jwt_secret: str = "local-dev-only-not-a-real-secret"  # noqa: S105 - local default, overridden per environment
    auth_jwt_issuer: str = "securedox-local"
    auth_jwt_algorithm: str = "HS256"
    auth_token_ttl_seconds: int = 3600
    #: Tolerance for clock differences between the instance that issued a
    #: token and the one verifying it. Without it, a token whose nbf/iat is
    #: the issuing second is rejected by a verifier whose clock reads a few
    #: milliseconds earlier (seen as an intermittent 401 right after login).
    auth_clock_skew_seconds: int = Field(default=30, ge=0, le=300)

    # --- storage ---
    storage_backend: Literal["local", "s3"] = "local"
    storage_local_path: str = "/var/lib/securedox/storage"
    max_upload_bytes: int = 10 * 1024 * 1024
    allowed_mime_types: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "application/pdf",
            "image/png",
            "image/jpeg",
            "image/tiff",
        ]
    )

    # --- ocr ---
    ocr_provider: OcrProvider = "mock"
    ocr_confidence_threshold: float = 0.80

    # --- observability ---
    metrics_enabled: bool = True

    @field_validator("api_cors_origins", "allowed_mime_types", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        """Accept both a JSON list and a plain comma-separated env string."""
        if not isinstance(value, str):
            return value
        raw = value.strip()
        if raw.startswith("["):
            # These fields opt out of the env source's decoding, so a JSON
            # list arrives here as a string and has to be parsed explicitly.
            return json.loads(raw)
        return [item.strip() for item in raw.split(",") if item.strip()]

    @model_validator(mode="after")
    def _require_private_jwt_secret(self) -> Self:
        """Refuse to start a deployed environment with a guessable signing key."""
        if self.securedox_env in ("local", "ci"):
            return self
        secret = self.auth_jwt_secret.strip()
        if secret in _PUBLIC_JWT_SECRETS or len(secret) < _MIN_JWT_SECRET_LENGTH:
            raise ValueError(
                f"AUTH_JWT_SECRET must be a private value of at least "
                f"{_MIN_JWT_SECRET_LENGTH} characters when SECUREDOX_ENV={self.securedox_env}"
            )
        return self

    @property
    def is_production(self) -> bool:
        return self.securedox_env == "production"


@lru_cache
def get_settings() -> Settings:
    """Cached accessor so settings are parsed once per process."""
    return Settings()
