"""Worker configuration.

Separate from the API's `Settings` even though several keys overlap: the worker
is deployed independently and must be able to scale, restart and be configured
without touching the API. Sharing one settings class would silently couple them.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn
from pydantic_settings import BaseSettings, SettingsConfigDict


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    securedox_env: Literal["local", "ci", "staging", "production"] = "local"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"
    service_name: str = "securedox-worker"
    service_version: str = "0.1.0"

    database_url: PostgresDsn = Field(
        default=PostgresDsn(
            "postgresql+asyncpg://securedox:securedox_local_pw@localhost:5432/securedox"
        )
    )
    redis_url: RedisDsn = Field(default=RedisDsn("redis://localhost:6379/0"))
    queue_name: str = "securedox:intake"

    storage_backend: Literal["local", "s3"] = "local"
    storage_local_path: str = "/var/lib/securedox/storage"

    # --- ocr ---
    ocr_provider: Literal["mock", "tesseract", "vendor"] = "mock"
    ocr_vendor_url: str = ""
    ocr_vendor_api_key: str = ""
    ocr_timeout_seconds: int = 30
    ocr_confidence_threshold: float = Field(default=0.80, ge=0.0, le=1.0)
    #: Only the chaos suite raises this; it makes the mock adapter misread.
    ocr_degradation_rate: float = Field(default=0.0, ge=0.0, le=1.0)

    # --- concurrency and retries ---
    worker_concurrency: int = Field(default=4, ge=1, le=64)
    #: Total attempts per job, the first one included, despite the name (kept
    #: for config compatibility). After the last failed attempt the job goes to
    #: the dead-letter queue. 5 attempts wait about 1 + 4 + 15 + 60 s (with
    #: jitter) between tries, so an OCR vendor outage of a minute or so is
    #: ridden out. With 3, a job was dead-lettered about 5 s after its first
    #: failure.
    worker_max_retries: int = Field(default=5, ge=0, le=10)
    worker_job_timeout_seconds: int = Field(default=120, ge=1)
    #: Blocking pop timeout. Bounded so a shutdown signal is noticed promptly
    #: instead of after a job finally arrives.
    poll_timeout_seconds: int = Field(default=5, ge=1, le=60)

    @property
    def redis_socket_timeout(self) -> float:
        """Bound on one Redis command. Longer than the blocking queue read
        (BLMOVE waits up to poll_timeout_seconds), or every idle poll would
        time out."""
        return float(self.poll_timeout_seconds + 5)

    #: How often the outbox relay looks for jobs the API staged but could not
    #: publish (Redis down, or the API died between commit and publish).
    outbox_relay_interval_seconds: int = Field(default=10, ge=1, le=300)
    #: How often the maintenance loop refreshes this worker's heartbeat, moves
    #: due retries back onto the queue, and recovers jobs of dead workers.
    maintenance_interval_seconds: float = Field(default=1.0, gt=0, le=30)
    #: A worker whose heartbeat is older than this is presumed dead, and the
    #: jobs it had taken are put back on the queue. Must comfortably exceed
    #: the maintenance interval, or a busy but live worker would be reaped.
    consumer_heartbeat_ttl_seconds: int = Field(default=15, ge=3, le=300)
    #: A document whose non-terminal status has not changed for this long is
    #: counted as stuck (securedox_documents_stuck, alert DocumentsStuck).
    #: Well above the longest legitimate gap: the job timeout plus the
    #: longest backoff.
    stuck_document_after_seconds: int = Field(default=900, ge=60)
    #: How often the maintenance loop runs the stuck-document query.
    stuck_check_interval_seconds: int = Field(default=60, ge=5, le=3600)

    metrics_enabled: bool = True
    metrics_port: int = 9100

    @property
    def dead_letter_queue(self) -> str:
        return f"{self.queue_name}:dead"

    @property
    def delayed_queue(self) -> str:
        """Sorted set of retries, scored by the epoch second they are due."""
        return f"{self.queue_name}:delayed"

    @property
    def consumers_key(self) -> str:
        """Set of consumer ids that have registered a processing list."""
        return f"{self.queue_name}:consumers"

    def processing_queue(self, consumer_id: str) -> str:
        """Jobs one consumer has taken and not yet finished."""
        return f"{self.queue_name}:processing:{consumer_id}"

    def heartbeat_key(self, consumer_id: str) -> str:
        return f"{self.queue_name}:heartbeat:{consumer_id}"

    @staticmethod
    def db_application_name(consumer_id: str) -> str:
        """Postgres application_name of one consumer's sessions (63-byte cap)."""
        return f"securedox-worker:{consumer_id}"[:63]


@lru_cache
def get_worker_settings() -> WorkerSettings:
    return WorkerSettings()
