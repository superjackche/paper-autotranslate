"""The documented AI Studio v2 asynchronous HTTP API."""

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from PIL import Image, UnidentifiedImageError
from pydantic import ValidationError

from .config import MIB, PROVIDER_URL
from .documents import require_space, sync_directory
from .models import MEDIA_TYPES, MODELS, Asset, Mode, Page

API_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
IMAGE_FORMATS = {
    fmt: media for media, (_, fmt) in MEDIA_TYPES.items() if media.startswith("image/")
}
OPTIONS: dict[Mode, dict[str, bool]] = {
    "layout": {
        "useDocOrientationClassify": False,
        "useDocUnwarping": False,
        "useLayoutDetection": True,
        "restructurePages": False,
        "visualize": False,
    },
    "text": {
        "useDocOrientationClassify": False,
        "useDocUnwarping": False,
        "useTextlineOrientation": False,
        "visualize": False,
    },
}


def options_for(mode: Mode, assets: bool) -> dict[str, bool]:
    options = dict(OPTIONS[mode])
    if mode == "layout":
        options["returnMarkdownImages"] = assets
    return options


Disposition = Literal["terminal", "retry", "queue_full"]


class PaddleError(Exception):
    def __init__(
        self, code: str, disposition: Disposition = "terminal", retry_after: float = 0
    ) -> None:
        super().__init__(code)
        self.code = code
        self.disposition = disposition
        self.retry_after = retry_after


@dataclass(frozen=True)
class RemoteStatus:
    state: Literal["pending", "running", "done", "failed"]
    jsonl_url: str | None
    provider_model_evidence: dict[str, object] | None = None


def is_provider_asset(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.hostname is not None
            and parsed.hostname.endswith(".bcebos.com")
            and parsed.port in {None, 443}
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
        )
    except ValueError:
        return False


def require_job_id(value: object) -> str:
    if not isinstance(value, str) or not API_IDENTIFIER.fullmatch(value):
        raise PaddleError("provider_response_invalid", "retry")
    return value


class Paddle:
    def __init__(self, client: httpx.AsyncClient, token: str, disk_reserve: int) -> None:
        self.client = client
        self.authorization = {"Authorization": f"Bearer {token}"}
        self.disk_reserve = disk_reserve

    async def submit(
        self, path: Path, media_type: str, mode: Mode, options: dict[str, bool], batch_id: str,
        requested_model: str | None = None,
    ) -> tuple[str, dict[str, object]]:
        name = "input" + MEDIA_TYPES[media_type][0]
        model = MODELS[mode] if requested_model is None else requested_model
        form = {"model": model, "optionalPayload": json.dumps(options), "batchId": batch_id}
        with path.open("rb") as source:
            data = await self._request(
                "POST", "", data=form, files={"file": (name, source, media_type)}
            )
        return require_job_id(data.get("jobId")), {
            key: value for key, value in data.items()
            if key in {"model", "actualModel", "providerModel", "provider_model", "actual_model"}
            and isinstance(value, (str, int, float)) and not isinstance(value, bool)
        }

    def _provider_evidence(self, data: dict[str, object]) -> dict[str, object]:
        evidence = {}
        for key in ("model", "actualModel", "providerModel", "provider_model", "actual_model"):
            value = data.get(key)
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                evidence[key] = value
        return evidence

    @staticmethod
    def _jsonl_evidence(path: Path) -> dict[str, object]:
        evidence = {}
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                for container in (row, row.get("result", {}), row.get("dataInfo", {})):
                    if not isinstance(container, dict):
                        continue
                    for key in ("model", "actualModel", "providerModel", "provider_model", "actual_model"):
                        value = container.get(key)
                        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                            evidence.setdefault(key, value)
        return evidence

    async def find_batch(self, batch_id: str) -> list[str]:
        data = await self._request("GET", f"/batch/{batch_id}")
        jobs = data.get("extractResult")
        if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
            raise PaddleError("provider_response_invalid", "retry")
        return [require_job_id(job.get("jobId")) for job in jobs]

    async def status(self, job_id: str) -> RemoteStatus:
        data = await self._request("GET", "/" + require_job_id(job_id))
        state = data.get("state")
        result = data.get("resultUrl")
        if data.get("jobId") != job_id or state not in {"pending", "running", "done", "failed"}:
            raise PaddleError("provider_response_invalid", "retry")
        jsonl_url = result.get("jsonUrl") if isinstance(result, dict) else None
        if state == "done" and not isinstance(jsonl_url, str):
            raise PaddleError("provider_result_missing", "retry")
        return RemoteStatus(
            state, jsonl_url if isinstance(jsonl_url, str) else None,
            self._provider_evidence(data),
        )

    async def _request(
        self,
        method: str,
        suffix: str,
        *,
        data: dict[str, str] | None = None,
        files: dict[str, tuple] | None = None,
    ) -> dict[str, object]:
        try:
            response = await self.client.request(
                method, PROVIDER_URL + suffix, headers=self.authorization, data=data, files=files
            )
        except httpx.RequestError:
            raise PaddleError("provider_unreachable", "retry") from None
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        code = payload.get("code", payload.get("errorCode"))
        status = response.status_code
        header = response.headers.get("Retry-After", "")
        retry_after = min(int(header), 3600) if re.fullmatch(r"[0-9]{1,8}", header) else 0
        if str(code) == "10010" and (response.is_success or status in {400, 429}):
            raise PaddleError("provider_queue_full", "queue_full", retry_after)
        if status in {401, 403}:
            raise PaddleError("provider_auth_failed")
        if status == 429:
            raise PaddleError("provider_rate_limited", "retry", retry_after)
        if status in {400, 413, 415, 422} and method == "POST":
            text = json.dumps(payload, ensure_ascii=False).casefold()
            model_rejected = any(marker in text for marker in (
                "model rejected", "rejected model", "invalid model", "unsupported model",
                "unknown model", "model not support", "model not found",
                "model not allowed", "unauthorized model",
            ))
            if model_rejected:
                raise PaddleError("provider_model_rejected")
            raise PaddleError("provider_input_rejected")
        if status == 404 and method == "GET":
            raise PaddleError("provider_job_missing", "retry")
        if not response.is_success or str(code) != "0" or not isinstance(payload.get("data"), dict):
            # An unrecognized response to POST leaves the submission outcome unknown.
            raise PaddleError("provider_response_invalid", "retry", retry_after)
        return payload["data"]

    async def pages(
        self,
        url: str,
        mode: Mode,
        numbers: tuple[int, ...],
        assets: bool,
        directory: Path,
        job_path: str,
    ) -> tuple[list[Page], dict[str, object]]:
        await self._download(url, directory / "result.jsonl", 256 * MIB)
        evidence = self._jsonl_evidence(directory / "result.jsonl")
        items = list(read_pages(directory / "result.jsonl", mode, len(numbers)))
        pages = []
        for number, (structured, markdown, images, width, height) in zip(
            numbers, items, strict=True
        ):
            local = []
            if assets:
                for index, (label, image_url) in enumerate(images.items(), start=1):
                    name = f"page-{number:06d}-image-{index:04d}"
                    staging = directory / (name + ".download")
                    digest, count, _ = await self._download(image_url, staging, 25 * MIB)
                    try:
                        with Image.open(staging) as image:
                            media_type = IMAGE_FORMATS[image.format]
                            image.verify()
                    except (
                        KeyError,
                        ValueError,
                        OSError,
                        UnidentifiedImageError,
                        Image.DecompressionBombError,
                    ):
                        staging.unlink(missing_ok=True)
                        raise PaddleError("provider_asset_media_type") from None
                    name += MEDIA_TYPES[media_type][0]
                    staging.replace(directory / name)
                    sync_directory(directory)
                    local.append(
                        Asset(
                            name=name,
                            path=f"{job_path}/assets/{name}",
                            media_type=media_type,
                            sha256=digest,
                            size_bytes=count,
                        )
                    )
                    markdown = markdown.replace(label, name)
                    if image_url != label:
                        markdown = markdown.replace(image_url, name)
            try:
                pages.append(
                    Page(
                        number=number,
                        markdown=markdown,
                        structured=structured,
                        assets=local,
                        width=width,
                        height=height,
                    )
                )
            except ValidationError:
                raise PaddleError("provider_result_invalid") from None
        return pages, evidence

    async def _download(self, url: str, path: Path, limit: int) -> tuple[str, int, str]:
        if not is_provider_asset(url):
            raise PaddleError("provider_asset_origin")
        temporary = path.with_suffix(path.suffix + ".tmp")
        digest, size = sha256(), 0
        try:
            async with self.client.stream("GET", url) as response:
                if not response.is_success:
                    raise PaddleError("provider_asset_unavailable", "retry")
                require_space(path.parent, limit, self.disk_reserve)
                media_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                with temporary.open("wb") as stream:
                    async for chunk in response.aiter_bytes(64 * 1024):
                        size += len(chunk)
                        if size > limit:
                            raise PaddleError("provider_asset_too_large")
                        digest.update(chunk)
                        stream.write(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
            if not size:
                raise PaddleError("provider_asset_empty", "retry")
            temporary.replace(path)
            sync_directory(path.parent)
            return digest.hexdigest(), size, media_type
        except httpx.RequestError:
            raise PaddleError("provider_asset_unavailable", "retry") from None
        finally:
            temporary.unlink(missing_ok=True)


def read_pages(
    path: Path, mode: Mode, expected: int
) -> Iterator[tuple[dict[str, object], str, dict[str, str], int | None, int | None]]:
    count, indices = 0, []
    key = "layoutParsingResults" if mode == "layout" else "ocrResults"
    try:
        with path.open("rb") as stream:
            for line in stream:
                if not line.strip():
                    continue
                result = json.loads(line)["result"]
                items = result[key]
                if not isinstance(items, list):
                    raise ValueError
                info = result.get("dataInfo")
                dimensions = info.get("pages") if isinstance(info, dict) else None
                if not isinstance(dimensions, list) or len(dimensions) != len(items):
                    dimensions = [{} for _ in items]
                for item, metadata in zip(items, dimensions, strict=True):
                    structure = item["prunedResult"]
                    if not isinstance(structure, dict):
                        raise ValueError
                    width, height = image_dimensions(structure, metadata)
                    count += 1
                    if count > expected:
                        raise PaddleError("provider_page_count_mismatch")
                    index = item.get("pageIndex", structure.get("page_index"))
                    indices.append(index)
                    if mode == "layout":
                        markdown = item["markdown"]["text"]
                        images = item["markdown"].get("images", {})
                        if (
                            not isinstance(markdown, str)
                            or not isinstance(images, dict)
                            or any(
                                not isinstance(k, str) or not k or not isinstance(v, str)
                                for k, v in images.items()
                            )
                        ):
                            raise ValueError
                    else:
                        lines = structure["rec_texts"]
                        if not isinstance(lines, list) or any(
                            not isinstance(s, str) for s in lines
                        ):
                            raise ValueError
                        markdown, images = "\n".join(lines), {}
                    yield structure, markdown, images, width, height
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PaddleError("provider_result_invalid") from None
    if count != expected:
        raise PaddleError("provider_page_count_mismatch")
    if any(index is not None for index in indices) and (
        any(type(index) is not int for index in indices)
        or indices not in (list(range(expected)), list(range(1, expected + 1)))
    ):
        raise PaddleError("provider_page_order_mismatch")


def image_dimensions(structure: dict, metadata: object) -> tuple[int | None, int | None]:
    for candidate in (structure, metadata):
        if isinstance(candidate, dict):
            width, height = candidate.get("width"), candidate.get("height")
            if type(width) is int and type(height) is int and width > 0 and height > 0:
                return width, height
    return None, None
