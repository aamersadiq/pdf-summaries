import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from pdfsum.limits import (
    CONNECT_TIMEOUT_SECONDS,
    DATABASE_TIMEOUT_SECONDS,
    LOCK_RENEW_SECONDS,
)


class Settings(BaseSettings):
    """All settings. Names and defaults follow .env.example."""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,  # an error may not print a value: it can be a secret
    )

    # Secrets
    anthropic_api_key: SecretStr = SecretStr("")
    database_url: SecretStr = SecretStr("postgresql://pdfsum@postgres:5432/pdfsum")

    # Folders
    input_dir: Path = Path("./data/input")
    processed_dir: Path = Path("./data/processed")
    failed_dir: Path = Path("./data/failed")
    eval_dataset_dir: Path = Path("./evals/dataset")

    # Announcement ID (read from the filename)
    asx_id_pattern: str = r"(?<!\d)(\d{8})(?!\d)"

    # The most one database statement may take, waits for a lock included (``db/engine.py``).
    database_timeout_seconds: float = Field(default=DATABASE_TIMEOUT_SECONDS, ge=1)

    # Worker
    poll_interval_seconds: int = 30
    file_stable_seconds: int = 10
    max_concurrency: int = 4
    max_attempts: int = 3
    lock_ttl_seconds: int = 900
    # How long the worker starts no document once the provider cannot be used at all (a bad key,
    # no credit, an unknown model). A busy provider has its own pauses (``pipeline/pause.py``).
    provider_pause_seconds: int = Field(default=300, ge=1)
    # How long a stopped worker lets the current document go on before it cuts the model call.
    # Compose must wait longer than this before it kills the worker (WORKER_STOP_GRACE_PERIOD).
    stop_grace_seconds: float = Field(default=90, gt=0)
    # Touched by the worker on every loop; `pdfsum healthcheck` (the compose healthcheck)
    # is healthy only while it is fresh. /tmp is writable whatever user the worker runs as.
    heartbeat_file: Path = Path("/tmp/pdfsum-worker.heartbeat")

    # LLM provider ("fake" is for tests and demos only; never valid for an eval run).
    llm_provider: Literal["anthropic", "ollama", "fake"] = "ollama"
    ollama_base_url: str = "http://ollama:11434"
    ollama_summary_model: str = "lfm3-vl:2b-q4_K_M"
    ollama_judge_model: str = "lfm3-vl:2b-q4_K_M"
    ollama_max_pages_per_request: int = 5
    ollama_max_concurrency: int = 1
    ollama_num_ctx: int = 32768
    llm_timeout_seconds: float = 600
    llm_max_output_tokens: int = 8000

    # Models and prompts (Claude)
    summary_model: str = "claude-sonnet-5-5"
    judge_model: str = "claude-opus-5-5"
    prompt_version: str = "v2"
    judge_prompt_version: str = "v1"
    draft_prompt_version: str = "v2"
    prompts_dir: Path = Path("prompts")
    prices_file: Path = Path("config/prices.yaml")
    tone_denylist_file: Path = Path("config/tone_denylist.txt")

    # Only PDFs with at most this many pages are summarised; longer ones fail as
    # too_many_pages until long-document summarising is switched on in a later phase.
    max_pages: int = Field(default=10, ge=1)

    # Large documents
    max_pages_per_request: int = 100
    summary_context_tokens: int = 1_000_000
    section_pages: int = 40
    long_doc_pages: int = 20

    # What live work (the summaries and the live judge) may spend on Claude in a day and in a
    # month, Sydney time. Test runs have their own limit. (``pipeline/spending.py``)
    live_daily_limit_usd: Decimal = Field(default=Decimal(5), gt=0, allow_inf_nan=False)
    live_monthly_limit_usd: Decimal = Field(default=Decimal(50), gt=0, allow_inf_nan=False)

    # Evaluation
    judge_sample_rate: float = Field(default=0.05, ge=0, le=1)
    eval_thresholds_file: Path = Path("config/eval_thresholds.yaml")

    # Tracing: self-hosted Langfuse
    langfuse_enabled: bool = True
    langfuse_host: str = "http://langfuse-web:3000"
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_review_queue: str = "Summary review"
    review_sync_seconds: int = Field(default=60, ge=1)

    @field_validator("asx_id_pattern")
    @classmethod
    def _valid_regex(cls, value: str) -> str:
        try:
            re.compile(value, re.ASCII)
        except re.error as exc:
            raise ValueError(f"ASX_ID_PATTERN is not a valid regular expression: {exc}") from exc
        return value

    @model_validator(mode="after")
    def _timeout_inside_lock(self) -> "Settings":
        # A call may run up to the connect timeout past its limit (``llm/deadline.py``),
        # and the lock is renewed at most every LOCK_RENEW_SECONDS.
        if (
            self.llm_timeout_seconds + CONNECT_TIMEOUT_SECONDS + LOCK_RENEW_SECONDS
            >= self.lock_ttl_seconds
        ):
            raise ValueError(
                f"LLM_TIMEOUT_SECONDS ({self.llm_timeout_seconds:g}) plus the connect timeout "
                f"({CONNECT_TIMEOUT_SECONDS:g}) plus the lock renewal interval "
                f"({LOCK_RENEW_SECONDS:g}) must be less than LOCK_TTL_SECONDS "
                f"({self.lock_ttl_seconds}), so a model call can never outlive the "
                "document's lock"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
