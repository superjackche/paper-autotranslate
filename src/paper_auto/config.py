"""Strict runtime settings; credentials are separate files, never settings values."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PAPER_AUTO_", extra="forbid", frozen=True)

    database_url: str = "postgresql+psycopg://paper-api@localhost/paper_auto"
    state_dir: Path = Field(default_factory=lambda: Path.home() / ".local/state/paper-auto-v5")
    dispatch_dir: Path = Field(default_factory=lambda: Path.home() / ".local/state/paper-auto-v5/dispatch")
    source_archive: Path = Path("/opt/paper-auto-v5/paper-auto-v5-source.tar.gz")
    zotero_credentials_file: Path | None = None
    webdav_credentials_file: Path | None = None
    stepfun_key_file: Path = Path("/etc/zotero-translation/secrets/stepfun.key")
    stepfun_base_url: str = "https://api.stepfun.com/v1"
    ocr_gateway_token_file: Path | None = None
    backend_token_file: Path | None = None
    max_parallel_jobs: int = Field(default=3, ge=1, le=8)
    poll_seconds: int = Field(default=5, ge=1)
    lease_seconds: int = Field(default=180, ge=120)
    heartbeat_timeout_seconds: int = Field(default=120, ge=1)
    max_interrupted_attempts: int = Field(default=3, ge=1)
    min_free_bytes: int = Field(default=0, ge=0)
    min_available_memory_bytes: int = Field(default=0, ge=0)
    model_policy: Literal["primary", "quality", "preview"] = "quality"
    coordinator_enabled: bool = False
    model_family: str = "Index-Translate"
    preferred_size_b: int = Field(default=35, gt=0)
    fallback_sizes_b: list[int] = Field(default_factory=lambda: [9])
    preview_sizes_b: list[int] = Field(default_factory=lambda: [9, 2])
    long_context_candidates: list[str] = Field(
        default_factory=lambda: ["IndexTeam/Index-Nailong-9B"]
    )
    preferred_model_id: str | None = None

    @model_validator(mode="after")
    def separate_secret_files(self):
        if self.backend_token_file is not None and self.backend_token_file.exists():
            if self.backend_token_file.stat().st_mode & 0o077:
                raise ValueError("backend token file must not be accessible by group or others")
        for path in (
            self.zotero_credentials_file,
            self.webdav_credentials_file,
            self.ocr_gateway_token_file,
            self.stepfun_key_file,
        ):
            if path is not None and path.exists() and path.stat().st_mode & 0o077:
                raise ValueError("credential files must not be accessible by group or others")
        return self


# Explicit alias for callers that use the short name.
Config = Settings
SecretValue = SecretStr
