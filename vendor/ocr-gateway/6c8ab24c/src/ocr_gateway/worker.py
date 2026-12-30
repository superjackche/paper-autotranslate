"""Prepare files, advance durable provider jobs, and deliver completion events."""

import asyncio
import hmac
import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import time
from typing import TypeVar

import httpx
from pydantic import BaseModel, Field, JsonValue, ValidationError

from .config import Settings
from .documents import atomic_write, prepare_parts, sha256_file
from .models import CallbackEvent, Page, Problem, Result
from .paddle import Paddle, PaddleError
from .store import Store

LOG = logging.getLogger("ocr_gateway.worker")
T = TypeVar("T")
ERRORS = {
    "provider_job_failed": "Paddle reported a failed job",
    "provider_page_count_mismatch": "Paddle returned a different number of pages than submitted",
    "provider_page_order_mismatch": "Paddle returned inconsistent page indices",
    "provider_auth_failed": "Paddle rejected the configured credential",
    "provider_input_rejected": "Paddle rejected the input file or options",
    "provider_model_rejected": "Paddle rejected the requested layout model",
    "provider_queue_full": "Paddle's submission queue stayed full through the retry budget",
    "provider_timeout": "The accepted Paddle job exceeded the processing deadline",
    "submission_unknown": "The Paddle submission could not be reconciled by batch ID",
    "submission_multiple_jobs": "Paddle returned multiple jobs for one submission intent",
    "input_changed": "The stored input does not match its submission hash",
    "storage_error": "OCR could not read or persist an artifact",
    "invalid_checkpoint": "The stored OCR results do not match the expected page manifest",
    "provider_model_mismatch": "Paddle returned conflicting model evidence for one batch",
}


def error_detail(code: str) -> dict[str, str]:
    return {
        "code": code,
        "message": ERRORS.get(code, "Paddle returned an invalid or unavailable result"),
    }


def sign_callback(secret: str, timestamp: str, body: bytes) -> str:
    return "v1=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, sha256).hexdigest()


class Checkpoint(BaseModel):
    provider_id: str
    input_sha256: str
    pages: list[Page]
    provider_model_evidence: dict[str, JsonValue] = Field(default_factory=dict)


@dataclass(frozen=True)
class Destination:
    url: str
    secret: str


async def on_disk(operation: Callable[[], T]) -> T:
    """Keep the instance lock until an already-started filesystem write has finished."""
    work = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.gather(work, return_exceptions=True)
        raise


class Worker:
    def __init__(self, store: Store, paddle: Paddle, settings: Settings) -> None:
        self.store = store
        self.paddle = paddle
        self.settings = settings

    async def run(self) -> None:
        tasks: dict[tuple[str, int], asyncio.Task[None]] = {}
        prepare_key = ("prepare", 0)
        try:
            while True:
                for key in [key for key, task in tasks.items() if task.done()]:
                    await tasks.pop(key)
                if prepare_key not in tasks:
                    job = self.store.next_to_prepare(self.settings.max_inflight)
                    if job:
                        tasks[prepare_key] = asyncio.create_task(self.prepare(job))
                for part in self.store.ready_parts(self.settings.max_inflight):
                    key = (part["job_id"], part["number"])
                    if key in tasks:
                        continue
                    if part["status"] == "queued":
                        self.store.begin_submission(part)
                    tasks[key] = asyncio.create_task(self.advance(part))
                for job in self.store.ready_to_finish():
                    key = (job["id"], 0)
                    if key not in tasks:
                        tasks[key] = asyncio.create_task(self.finish(job))
                await asyncio.sleep(self.settings.scheduler_seconds)
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

    async def prepare(self, job: sqlite3.Row) -> None:
        upload = json.loads(job["upload"])
        path = self.store.job_path(job["id"]) / job["source_file"]
        limit = (
            self.settings.layout_pages_per_part
            if upload["mode"] == "layout"
            else (self.settings.text_pages_per_part)
        )
        try:
            total, files = await on_disk(
                lambda: prepare_parts(
                    path, upload["media_type"], upload["ranges"], limit, self.settings
                )
            )
        except Problem as exc:
            self.store.terminal(job, {"code": exc.code, "message": exc.message})
        except OSError:
            self.store.terminal(job, error_detail("storage_error"))
        else:
            self.store.prepared(job["id"], total, files)

    async def advance(self, part: sqlite3.Row) -> None:
        try:
            match part["status"]:
                case "queued":
                    await self.submit(part)
                case "submitting":
                    await self.reconcile(part)
                case "accepted":
                    await self.fetch(part)
        except PaddleError as exc:
            if exc.disposition != "terminal":
                self.store.defer_part(part, max(self.settings.poll_seconds, exc.retry_after))
            else:
                self.store.failed_part(part, error_detail(exc.code))
        except Problem as exc:
            self.store.failed_part(part, {"code": exc.code, "message": exc.message})
        except OSError:
            self.store.failed_part(part, error_detail("storage_error"))

    async def submit(self, part: sqlite3.Row) -> None:
        path = self.store.job_path(part["job_id"]) / part["input_file"]
        if await asyncio.to_thread(sha256_file, path) != part["input_sha256"]:
            self.store.failed_part(part, error_detail("input_changed"))
            return
        upload = json.loads(part["upload"])
        try:
            provider_id, evidence = await self.paddle.submit(
                path,
                upload["media_type"],
                upload["mode"],
                json.loads(part["options"]),
                part["batch_id"],
                part["model"],
            )
        except PaddleError as exc:
            if exc.disposition != "queue_full":
                raise
            delay = min(600, self.settings.queue_backoff_seconds * 2 ** min(part["attempts"], 8))
            exhausted = part["attempts"] + 1 >= self.settings.queue_full_attempts
            self.store.queue_full(
                part,
                max(delay, exc.retry_after),
                final_error=error_detail(exc.code) if exhausted else None,
            )
        else:
            self.store.accepted_part(part, provider_id, self.settings.poll_seconds, evidence or None)

    async def reconcile(self, part: sqlite3.Row) -> None:
        if time() - part["started_at"] >= self.settings.reconcile_seconds:
            self.store.failed_part(part, error_detail("submission_unknown"))
            return
        try:
            providers = await self.paddle.find_batch(part["batch_id"])
        except PaddleError as exc:
            # Even a credential error here does not prove the preceding POST was rejected.
            self.store.defer_part(part, max(self.settings.poll_seconds, exc.retry_after))
            return
        if len(providers) == 1:
            evidence = json.loads(part["provider_model_evidence"] or "{}")
            self.store.accepted_part(part, providers[0], 0, evidence or None)
            remote = await self.paddle.status(providers[0])
            self.store.accepted_part(
                part, providers[0], self.settings.poll_seconds,
                remote.provider_model_evidence or None,
            )
        elif providers:
            self.store.failed_part(part, error_detail("submission_multiple_jobs"))
        else:
            self.store.defer_part(part, self.settings.poll_seconds)

    def checkpoint_path(self, part: sqlite3.Row) -> Path:
        return self.store.job_path(part["job_id"]) / f"part-{part['number']:06d}" / "pages.json"

    def load_part(self, part: sqlite3.Row) -> list[Page]:
        try:
            result = Checkpoint.model_validate_json(self.checkpoint_path(part).read_bytes())
        except ValidationError:
            raise PaddleError("invalid_checkpoint") from None
        if (
            result.provider_id != part["provider_id"]
            or result.input_sha256 != part["input_sha256"]
            or [page.number for page in result.pages] != json.loads(part["source_pages"])
        ):
            raise PaddleError("invalid_checkpoint")
        return result.pages

    async def fetch(self, part: sqlite3.Row) -> None:
        checkpoint = self.checkpoint_path(part)
        numbers = tuple(json.loads(part["source_pages"]))
        if checkpoint.is_file():
            pages = await asyncio.to_thread(self.load_part, part)
            self.store.completed_part(part, len(pages))
            return
        if time() - part["started_at"] >= self.settings.part_timeout_seconds:
            self.store.failed_part(part, error_detail("provider_timeout"))
            return
        status = await self.paddle.status(part["provider_id"])
        if status.state == "failed":
            self.store.failed_part(part, error_detail("provider_job_failed"))
        elif status.jsonl_url and status.state == "done":
            upload = json.loads(part["upload"])
            checkpoint.parent.mkdir(mode=0o700, exist_ok=True)
            pages, evidence = await self.paddle.pages(
                status.jsonl_url,
                upload["mode"],
                numbers,
                upload["assets"],
                checkpoint.parent,
                f"/v1/jobs/{part['job_id']}",
            )
            result = Checkpoint(
                provider_id=part["provider_id"], input_sha256=part["input_sha256"], pages=pages,
                provider_model_evidence=evidence,
            )
            await on_disk(lambda: atomic_write(checkpoint, result.model_dump_json().encode()))
            merged = dict(json.loads(part["provider_model_evidence"] or "{}"))
            for key, value in evidence.items():
                if key in merged and merged[key] != value:
                    raise PaddleError("provider_model_mismatch")
                merged[key] = value
            self.store.accepted_part(part, part["provider_id"], 0, merged or None)
            self.store.completed_part(part, len(pages))
        else:
            self.store.defer_part(part, self.settings.poll_seconds)

    async def finish(self, job: sqlite3.Row) -> None:
        parts = self.store.parts(job["id"])
        if error := next((part["error"] for part in parts if part["status"] == "failed"), None):
            self.store.terminal(job, json.loads(error))
            return
        try:
            await on_disk(lambda: self.merge(job, parts))
        except PaddleError as exc:
            self.store.terminal(job, error_detail(exc.code))
        except OSError:
            self.store.terminal(job, error_detail("storage_error"))
        else:
            self.store.terminal(job, None)

    def merge(self, job: sqlite3.Row, parts: list[sqlite3.Row]) -> None:
        directory = self.store.job_path(job["id"])
        pages = []
        for part in parts:
            source = self.checkpoint_path(part).parent
            for page in self.load_part(part):
                pages.append(page)
                for asset in page.assets:
                    link = directory / asset.name
                    if not link.exists():
                        link.hardlink_to(source / asset.name)
                    if link.stat().st_size != asset.size_bytes or sha256_file(link) != asset.sha256:
                        raise PaddleError("invalid_checkpoint")
        numbers = [page.number for page in pages]
        if len(numbers) != job["pages_total"] or numbers != sorted(set(numbers)):
            raise PaddleError("invalid_checkpoint")
        upload = json.loads(job["upload"])
        evidence: dict[str, JsonValue] = {}
        for part in parts:
            part_evidence = json.loads(part["provider_model_evidence"] or "{}")
            for key, value in part_evidence.items():
                if key in evidence and evidence[key] != value:
                    raise PaddleError("provider_model_mismatch")
                evidence[key] = value
        result = Result(
            job_id=job["id"],
            mode=upload["mode"],
            model=job["model"],
            provider_model_evidence=evidence,
            source={
                "sha256": upload["sha256"],
                "media_type": upload["media_type"],
                "size_bytes": upload["size_bytes"],
                "page_count": job["source_pages"],
            },
            pages=pages,
            markdown_path=f"/v1/jobs/{job['id']}/markdown",
        )
        markdown = "\n\n".join(
            f"<!-- original_page={page.number} -->\n{page.markdown}" for page in pages
        )
        atomic_write(directory / "document.md", (markdown + "\n").encode())
        atomic_write(directory / "result.json", result.model_dump_json().encode())


async def deliver_callbacks(
    store: Store,
    client: httpx.AsyncClient,
    destinations: dict[str, Destination],
    settings: Settings,
) -> None:
    while True:
        job = store.next_callback()
        if not job:
            await asyncio.sleep(settings.scheduler_seconds)
            continue
        destination = destinations.get(job["owner"])
        if not destination:
            store.callback_attempt(job["id"], "failed")
            continue
        status = store.status(job)
        event = CallbackEvent(
            event_id=f"{status.job_id}-{status.status}",
            type=f"ocr.job.{status.status}",
            job_id=status.job_id,
            status=status.status,
            result_path=status.result_path,
            error=status.error,
        )
        body = event.model_dump_json().encode()
        timestamp = str(int(time()))
        try:
            response = await client.post(
                destination.url,
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-OCR-Event": event.event_id,
                    "X-OCR-Timestamp": timestamp,
                    "X-OCR-Signature": sign_callback(destination.secret, timestamp, body),
                },
            )
        except httpx.RequestError:
            response = None
        if response is not None and response.is_success:
            store.callback_attempt(job["id"], "delivered")
        elif job["attempts"] + 1 >= settings.callback_attempts:
            store.callback_attempt(job["id"], "failed")
            LOG.warning("Callback delivery exhausted for job %s", job["id"])
        else:
            delay = min(3600, settings.callback_backoff_seconds * 2 ** min(job["attempts"], 10))
            store.callback_attempt(job["id"], "pending", delay)
