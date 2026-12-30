"""Operator configuration and credential loading."""

import os
import re
import stat
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import MODELS

PROVIDER_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
MIB = 1024 * 1024


def read_credential(path: Path) -> str:
    with path.open(encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (
            info.st_mode & 0o077 and not _systemd_credential(path, info)
        ):
            raise ValueError("Credential access must be restricted to its owner or service")
        value = stream.read(4097).strip()
    if not re.fullmatch(r"[!-~]{24,4096}", value):
        raise ValueError("Credential has an invalid format")
    return value


def _systemd_credential(path: Path, info: os.stat_result) -> bool:
    # Systemd can deliver root:service, 0440 credentials inside its private 0550 directory.
    configured = os.environ.get("CREDENTIALS_DIRECTORY")
    if not configured or stat.S_IMODE(info.st_mode) != 0o440:
        return False
    directory = path.resolve().parent
    if directory != Path(configured).resolve():
        return False
    parent = directory.stat()
    return (
        stat.S_ISDIR(parent.st_mode)
        and not (parent.st_mode & 0o027)
        and info.st_uid == parent.st_uid
        and info.st_gid == parent.st_gid
    )


class Callback(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    secret_file: Path

    @model_validator(mode="after")
    def validate_destination(self) -> "Callback":
        url = urlsplit(self.url)
        loopback = url.hostname in {"127.0.0.1", "::1", "localhost"}
        if (
            not url.hostname
            or url.username is not None
            or url.password is not None
            or url.fragment
            or url.query
            or not (url.scheme == "https" or (url.scheme == "http" and loopback))
        ):
            raise ValueError("Callbacks require an explicit HTTPS or loopback HTTP endpoint")
        return self


class Consumer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_file: Path
    callback: Callback | None = None


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state_dir: Path
    paddle_token_file: Path
    consumers: dict[str, Consumer]
    allowed_layout_models: list[str] = Field(
        default_factory=lambda: ["PaddleOCR-VL-1.6", "PaddleOCR-VL-1.8"]
    )
    max_inflight: int = Field(default=2, ge=1, le=8)
    max_pending: int = Field(default=64, ge=1)
    max_source_pages: int = Field(default=5_000, ge=200)
    max_input_bytes: int = Field(default=512 * MIB, ge=1)
    min_free_bytes: int = Field(default=2_048 * MIB, ge=0)
    part_max_bytes: int = Field(default=49_000_000, ge=1, le=49_000_000)
    layout_pages_per_part: int = Field(default=200, ge=1, le=200)
    text_pages_per_part: int = Field(default=100, ge=1, le=200)
    request_timeout_seconds: float = Field(default=90, gt=0)
    part_timeout_seconds: float = Field(default=14_400, gt=0)
    reconcile_seconds: float = Field(default=900, gt=0)
    queue_full_attempts: int = Field(default=8, ge=1)
    queue_backoff_seconds: float = Field(default=30, gt=0)
    poll_seconds: float = Field(default=15, gt=0)
    scheduler_seconds: float = Field(default=1, gt=0)
    callback_attempts: int = Field(default=10, ge=1)
    callback_backoff_seconds: float = Field(default=10, gt=0)

    @model_validator(mode="after")
    def require_consumers(self) -> "Settings":
        if not self.consumers or any(
            not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name) for name in self.consumers
        ):
            raise ValueError("Configure at least one consumer with a lowercase identifier")
        if (
            not self.allowed_layout_models
            or any(not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value)
                   for value in self.allowed_layout_models)
            or len(set(self.allowed_layout_models)) != len(self.allowed_layout_models)
            or MODELS["layout"] not in self.allowed_layout_models
        ):
            raise ValueError("Allowed layout models must include the legacy default and be unique")
        return self


def load_settings(path: Path) -> Settings:
    with path.open("rb") as stream:
        return Settings.model_validate(tomllib.load(stream))
