"""Version 1 wire models and error codes."""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, JsonValue

Mode = Literal["layout", "text"]
JobState = Literal["queued", "running", "succeeded", "failed"]
DeliveryState = Literal["pending", "delivered", "failed"]

MODELS: dict[Mode, str] = {"layout": "PaddleOCR-VL-1.6", "text": "PP-OCRv6"}
MEDIA_TYPES = {
    "application/pdf": (".pdf", "PDF"),
    "image/png": (".png", "PNG"),
    "image/jpeg": (".jpg", "JPEG"),
    "image/bmp": (".bmp", "BMP"),
    "image/tiff": (".tiff", "TIFF"),
    "image/webp": (".webp", "WEBP"),
}


class ErrorBody(BaseModel):
    code: str
    message: str


class Source(BaseModel):
    sha256: str
    media_type: str
    size_bytes: int
    page_count: int | None


class JobStatus(BaseModel):
    schema_version: Literal[1] = 1
    job_id: str
    status: JobState
    mode: Mode
    model: str
    provider_model_evidence: dict[str, JsonValue] | None = None
    source: Source
    pages_total: int | None
    pages_done: int
    result_path: str | None = None
    error: ErrorBody | None = None
    callback_status: DeliveryState | None = None


class Asset(BaseModel):
    name: str
    path: str
    media_type: str
    sha256: str
    size_bytes: int


class Page(BaseModel):
    number: int
    markdown: str
    structured: dict[str, JsonValue]
    assets: list[Asset]
    width: int | None = None
    height: int | None = None


class Result(BaseModel):
    schema_version: Literal[1] = 1
    job_id: str
    mode: Mode
    model: str
    provider_model_evidence: dict[str, JsonValue] | None = None
    source: Source
    pages: list[Page]
    markdown_path: str


class CallbackEvent(BaseModel):
    schema_version: Literal[1] = 1
    event_id: str
    type: Literal["ocr.job.succeeded", "ocr.job.failed"]
    job_id: str
    status: Literal["succeeded", "failed"]
    result_path: str | None
    error: ErrorBody | None


class Problem(Exception):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class Upload:
    sha256: str
    size_bytes: int
    media_type: str
    mode: Mode
    ranges: str
    assets: bool
    notify: bool
