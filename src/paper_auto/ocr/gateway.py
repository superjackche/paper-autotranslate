"""Authenticated OCR Gateway client with explicit model fallback and evidence."""

import json
import os
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import fitz
import httpx


class OCRError(RuntimeError):
    def __init__(self, code: str, message: str = "", *, status_code: int | None = None):
        super().__init__(message or code)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class OCRCandidate:
    requested_model: str
    idempotency_key: str


@dataclass(frozen=True)
class OCRJob:
    job_id: str
    requested_model: str
    provider_model_evidence: dict | None
    actual_model: str | None
    evidence: str
    result: dict | None = None


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".part")
    data = json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    with temporary.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def observed_model(evidence: dict | None) -> str | None:
    if not evidence:
        return None
    values = [
        value for key, value in evidence.items()
        if key in {"model", "actualModel", "providerModel", "provider_model", "actual_model"}
        and isinstance(value, str) and value.strip()
    ]
    return values[0] if len(set(values)) == 1 else None


class OCRGateway:
    def __init__(
        self, base_url: str, token: str, *, client: httpx.Client | None = None,
        preferred_model: str = "PaddleOCR-VL-1.8", fallback_model: str = "PaddleOCR-VL-1.6",
        poll_seconds: float = 5, timeout_seconds: float = 30,
    ):
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("OCR gateway URL must be HTTP(S)")
        if not fallback_model:
            raise ValueError("An explicit fallback model is required")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.client = client or httpx.Client(timeout=timeout_seconds, trust_env=False)
        self.owns_client = client is None
        self.preferred_model = preferred_model
        self.fallback_model = fallback_model
        self.poll_seconds = poll_seconds

    @classmethod
    def from_files(cls, base_url: str, token_file: Path, **options) -> "OCRGateway":
        token = token_file.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError("OCR gateway token is empty")
        return cls(base_url, token, **options)

    def close(self) -> None:
        if self.owns_client:
            self.client.close()

    def __enter__(self) -> "OCRGateway":
        return self

    def __exit__(self, *_):
        self.close()

    def _headers(self, key: str | None = None, digest: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.token}"}
        if key is not None:
            headers["Idempotency-Key"] = key
        if digest is not None:
            headers["X-Content-SHA256"] = digest
        return headers

    def submit(
        self, source: Path, *, pages: list[int] | None = None,
        requested_model: str | None = None, idempotency_key: str | None = None,
    ) -> OCRJob:
        source = Path(source)
        digest = sha256()
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        digest = digest.hexdigest()
        model = requested_model or self.preferred_model
        key = idempotency_key or uuid4().hex
        headers = self._headers(key, digest)
        headers["Content-Type"] = "application/pdf"
        try:
            response = self.client.post(
                self.base_url + "/v1/jobs",
                params={"layout_model": model, "pages": _ranges(pages or [])},
                headers=headers, content=source.read_bytes(),
            )
        except OCRError:
            raise
        if response.status_code != 202:
            _raise_http(response)
        body = response.json()
        return OCRJob(
            body["job_id"], model, body.get("provider_model_evidence"),
            observed_model(body.get("provider_model_evidence")), "requested_only",
        )

    def reconcile(self, batch_id: str, *, requested_model: str | None = None) -> list[str]:
        """The canonical gateway reconciles internally; clients never resubmit an unknown POST."""
        raise OCRError("submission_unknown", "Reconcile OCR jobs through the gateway batch protocol")

    def status(self, job_id: str) -> dict:
        response = self.client.get(
            self.base_url + f"/v1/jobs/{job_id}", headers=self._headers()
        )
        if response.status_code != 200:
            _raise_http(response)
        return response.json()

    def result(self, job_id: str) -> dict:
        response = self.client.get(
            self.base_url + f"/v1/jobs/{job_id}/result", headers=self._headers()
        )
        if response.status_code != 200:
            _raise_http(response)
        return response.json()

    def wait(self, job_id: str, *, timeout_seconds: float = 3600) -> OCRJob:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            status = self.status(job_id)
            if status["status"] == "succeeded":
                result = self.result(job_id)
                evidence = result.get("provider_model_evidence")
                actual = observed_model(evidence)
                return OCRJob(
                    job_id, status["model"], evidence, actual,
                    "observed" if actual else "requested_only", result,
                )
            if status["status"] == "failed":
                error = status.get("error") or {}
                raise OCRError(
                    error.get("code", "provider_job_failed"),
                    error.get("message", ""), status_code=422,
                )
            time.sleep(self.poll_seconds)
        raise OCRError("provider_timeout", "OCR job exceeded the client deadline")

    def run(
        self, source: Path, pages: list[int] | None = None,
        *, requested_model: str | None = None, intent_dir: Path | None = None,
    ) -> tuple[OCRJob, dict]:
        """Persist submission intent, reconcile only via the same key, and fall back explicitly."""
        source = Path(source)
        digest = sha256(source.read_bytes()).hexdigest()
        model = requested_model or self.preferred_model
        batch_id = f"v5-{digest}-{model}"
        key = sha256(batch_id.encode()).hexdigest()
        candidate = OCRCandidate(model, key)
        intent_path = intent_dir / "intent.json" if intent_dir else None
        if intent_path and intent_path.exists():
            intent = json.loads(intent_path.read_text())
            if intent.get("batch_id") != batch_id:
                raise OCRError("ocr_intent_conflict", "Stored OCR intent differs from the request")
        elif intent_path:
            atomic_json(intent_path, {"batch_id": batch_id, "idempotency_key": key,
                                      "requested_model": model})
        job = self._submit_with_fallback(source, pages, candidate, batch_id, intent_path)
        job = self.wait(job.job_id)
        return job, {"requested_layout_model": job.requested_model,
                     "provider_model_evidence": job.provider_model_evidence,
                     "actual_model": job.actual_model, "evidence": job.evidence}

    def _submit_with_fallback(
        self, source: Path, pages: list[int] | None, candidate: OCRCandidate,
        batch_id: str, intent_path: Path | None,
    ) -> OCRJob:
        try:
            return self.submit(source, pages=pages, requested_model=candidate.requested_model,
                               idempotency_key=candidate.idempotency_key)
        except OCRError as exc:
            if exc.code != "provider_model_rejected" or candidate.requested_model == self.fallback_model:
                raise
            fallback = OCRCandidate(
                self.fallback_model,
                sha256(f"{batch_id}-fallback-{self.fallback_model}".encode()).hexdigest(),
            )
            if intent_path:
                atomic_json(intent_path, {
                    "batch_id": batch_id, "idempotency_key": fallback.idempotency_key,
                    "requested_model": fallback.requested_model,
                    "fallback_from": candidate.requested_model, "fallback_reason": exc.code,
                })
            return self.submit(source, pages=pages, requested_model=fallback.requested_model,
                               idempotency_key=fallback.idempotency_key)


def _ranges(pages: list[int]) -> str:
    if not pages:
        return ""
    if any(type(page) is not int or page < 1 for page in pages):
        raise ValueError("OCR page numbers are one-based positive integers")
    pages = sorted(set(pages))
    ranges, start, previous = [], pages[0], pages[0]
    for page in pages[1:]:
        if page != previous + 1:
            ranges.append(str(start) if start == previous else f"{start}-{previous}")
            start = page
        previous = page
    ranges.append(str(start) if start == previous else f"{start}-{previous}")
    return ",".join(ranges)


def _raise_http(response: httpx.Response) -> None:
    try:
        error = response.json().get("error", {})
    except ValueError:
        error = {}
    raise OCRError(error.get("code", "ocr_http_error"),
                   error.get("message", ""), status_code=response.status_code)


def layout_lines(layout: dict) -> tuple[list[str], list[list[float]]]:
    """Read OCR line arrays or PaddleOCR-VL layout blocks in raster coordinates."""
    if "rec_texts" in layout or "rec_boxes" in layout:
        texts, boxes = layout.get("rec_texts"), layout.get("rec_boxes")
        if not isinstance(texts, list) or not isinstance(boxes, list) or len(texts) != len(boxes):
            raise ValueError("OCR line arrays differ in length")
        return texts, boxes
    texts, boxes = [], []
    for block in layout.get("parsing_res_list", []):
        if block.get("block_label") != "text":
            continue
        text, box = block.get("block_content"), block.get("block_bbox")
        if not isinstance(text, str) or not isinstance(box, list) or len(box) != 4:
            raise ValueError("OCR layout text block is invalid")
        texts.append(text)
        boxes.append(box)
    return texts, boxes


def add_text_layer(page: fitz.Page, layout: dict, lines: dict | None = None) -> int:
    """Insert invisible OCR text without drawing over source pixels or protected regions."""
    blocks = layout.get("parsing_res_list", [])
    if (lines is None and not {"rec_texts", "rec_boxes"}.intersection(layout)
            and not any(block.get("block_label") == "text" for block in blocks)):
        # Keep images and tables protected on pages containing only captions.
        blocks = [
            {**block, "block_label": "text"}
            if block.get("block_label") in {"figure_title", "paragraph_title", "algorithm", "header"}
            else block
            for block in blocks
        ]
        layout = {**layout, "parsing_res_list": blocks}
    width, height = layout.get("width"), layout.get("height")
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("OCR layout dimensions are invalid")
    scale = fitz.Matrix(page.rect.width / width, page.rect.height / height)
    characters = 0
    protected: list[fitz.Rect] = []
    for block in layout.get("parsing_res_list", []):
        if block.get("block_label") in {
            "formula", "display_formula", "formula_number", "table", "image",
            "figure", "chart", "aside_text",
        }:
            protected.append(fitz.Rect(block["block_bbox"]))
        if block.get("block_label") == "text" and "$" in block.get("block_content", ""):
            rect = fitz.Rect(block["block_bbox"]) * scale
            from .text_layer import add_math_text
            protected.append(rect)
            inserted = add_math_text(page, rect, block["block_content"])
            if inserted == 0:
                raise ValueError("Math OCR block contains no text")
            characters += inserted
    texts, boxes = layout_lines(lines if lines is not None else layout)
    for text, box in zip(texts, boxes, strict=True):
        if not isinstance(text, str):
            raise ValueError("OCR line text is invalid")
        text = text.strip()
        if not text:
            continue
        if "\ufffd" in text or "\x00" in text:
            raise ValueError("OCR line text has an invalid Unicode CMap")
        rect = fitz.Rect(box)
        if (rect.is_empty or rect.x0 < 0 or rect.y0 < 0 or rect.x1 > width or rect.y1 > height):
            raise ValueError("OCR line bounding box lies outside the page")
        if any((rect & region).get_area() > rect.get_area() * 0.5 for region in protected):
            continue
        rect *= scale
        font = fitz.Font("helv" if all(ord(char) < 256 for char in text) else "cjk")
        size = min(14, rect.height * 0.8)
        while size >= 0.5:
            writer = fitz.TextWriter(page.rect)
            if not writer.fill_textbox(rect, text, font=font, fontsize=size, warn=None):
                writer.write_text(page, render_mode=3)
                characters += len(text)
                break
            size *= 0.9
        else:
            raise ValueError("OCR line cannot fit without losing text")
    return characters
