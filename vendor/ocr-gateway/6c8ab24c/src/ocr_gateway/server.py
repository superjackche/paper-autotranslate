"""The private, authenticated HTTP interface."""

import asyncio
import fcntl
import hmac
import os
import re
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import Settings, read_credential
from .documents import canonical_ranges, require_space
from .models import MEDIA_TYPES, MODELS, JobStatus, Mode, Problem, Result, Upload
from .paddle import Paddle, options_for
from .store import Store
from .worker import Destination, Worker, deliver_callbacks

JOB_ID = re.compile(r"[a-f0-9]{32}\Z")
ASSET_NAME = re.compile(r"page-[0-9]{6}-image-[0-9]{4}\.(?:png|jpg|bmp|tiff|webp)\Z")
ASSET_TYPES = {extension: media for media, (extension, _) in MEDIA_TYPES.items()}
INGRESS_SLOTS = 4


def create_app(settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        root = settings.state_dir
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if root.is_symlink() or root.stat().st_mode & 0o077:
            raise RuntimeError("OCR state must be in a private, owner-only directory")
        with (root / "instance.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (root / "jobs").mkdir(mode=0o700, exist_ok=True)
            (root / "staging").mkdir(mode=0o700, exist_ok=True)
            # This instance owns staging exclusively; these files have no committed jobs.
            for orphan in (root / "staging").glob("upload-*.tmp"):
                orphan.unlink()
            tokens = {name: read_credential(c.token_file) for name, c in settings.consumers.items()}
            destinations = {
                name: Destination(c.callback.url, read_credential(c.callback.secret_file))
                for name, c in settings.consumers.items()
                if c.callback
            }
            secrets = [*tokens.values(), *(d.secret for d in destinations.values())]
            if len(set(secrets)) != len(secrets):
                raise RuntimeError("Use a distinct token and callback key per consumer")
            app.state.tokens = tokens
            app.state.ingress = asyncio.Semaphore(INGRESS_SLOTS)
            store = Store(root, settings.max_pending)
            app.state.store = store
            try:
                async with (
                    httpx.AsyncClient(
                        transport=transport,
                        trust_env=False,
                        timeout=settings.request_timeout_seconds,
                    ) as upstream,
                    httpx.AsyncClient(transport=transport, trust_env=False, timeout=8) as callbacks,
                ):
                    paddle = Paddle(
                        upstream,
                        read_credential(settings.paddle_token_file),
                        settings.min_free_bytes,
                    )
                    worker = Worker(store, paddle, settings)
                    tasks = [
                        asyncio.create_task(worker.run(), name="ocr-worker"),
                        asyncio.create_task(
                            deliver_callbacks(store, callbacks, destinations, settings),
                            name="ocr-callbacks",
                        ),
                    ]
                    app.state.tasks = tasks
                    try:
                        yield
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                store.db.close()

    app = FastAPI(title="OCR Gateway", version="1", lifespan=lifespan, redoc_url=None)
    bearer = HTTPBearer(auto_error=False)

    async def authorized(
        request: Request,
        credential: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
    ) -> str:
        value = credential.credentials if credential and credential.credentials.isascii() else ""
        for name, token in request.app.state.tokens.items():
            if hmac.compare_digest(token, value):
                return name
        raise Problem("unauthorized", "A valid consumer bearer token is required", 401)

    @app.exception_handler(Problem)
    async def problem_handler(_: Request, exc: Problem) -> JSONResponse:
        headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else {}
        if exc.status_code == 429:
            headers["Retry-After"] = "15"
        return JSONResponse(
            {"error": {"code": exc.code, "message": exc.message}},
            status_code=exc.status_code,
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, _exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": "invalid_request", "message": "Invalid request fields"}},
            status_code=422,
        )

    @app.middleware("http")
    async def prevent_caching(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/healthz", include_in_schema=False)
    async def health(request: Request) -> dict[str, str]:
        if any(task.done() for task in request.app.state.tasks):
            raise Problem("worker_unhealthy", "A worker has stopped", 503)
        return {"status": "ok"}

    @app.post(
        "/v1/jobs",
        response_model=JobStatus,
        status_code=202,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    media: {"schema": {"type": "string", "format": "binary"}}
                    for media in MEDIA_TYPES
                },
            },
        },
    )
    async def submit(
        request: Request,
        owner: Annotated[str, Depends(authorized)],
        mode: Mode = "layout",
        pages: Annotated[str, Query(max_length=8_192)] = "",
        assets: bool | None = None,
        layout_model: Annotated[str | None, Query(max_length=128)] = None,
        notify: bool = False,
        idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
        x_content_sha256: Annotated[str | None, Header(pattern=r"^[a-f0-9]{64}$")] = None,
    ) -> JSONResponse:
        if any(task.done() for task in request.app.state.tasks):
            raise Problem("worker_unhealthy", "A worker has stopped", 503)
        media_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if media_type not in MEDIA_TYPES:
            raise Problem(
                "unsupported_media_type", "Upload a PDF or a supported original image", 415
            )
        if notify and settings.consumers[owner].callback is None:
            raise Problem("callback_not_configured", "This consumer has no configured callback")
        if mode == "text" and layout_model not in {None, MODELS["text"]}:
            raise Problem("invalid_model", "The text profile uses its configured model", 400)
        if layout_model is not None and not re.fullmatch(
            r"[A-Za-z0-9_.:-]{1,128}", layout_model
        ):
            raise Problem("invalid_model", "Invalid model identifier", 400)
        model = MODELS[mode] if layout_model is None else layout_model
        if mode == "layout" and model not in settings.allowed_layout_models:
            raise Problem("invalid_model", "The requested layout model is not allowed", 400)
        if mode == "text" and assets:
            raise Problem("invalid_options", "Image assets are available for the layout profile")
        if idempotency_key is not None and not re.fullmatch(
            r"[A-Za-z0-9_.:-]{1,128}", idempotency_key
        ):
            raise Problem("invalid_idempotency_key", "Use a nonempty ASCII identifier")
        ranges = canonical_ranges(pages)
        save_assets = mode == "layout" if assets is None else assets
        async with request.app.state.ingress:
            path, digest, size = await receive(request, settings)
            try:
                if x_content_sha256 and not hmac.compare_digest(x_content_sha256, digest):
                    raise Problem(
                        "source_digest_mismatch",
                        "The upload differs from its declared SHA-256",
                        409,
                    )
                upload = Upload(digest, size, media_type, mode, ranges, save_assets, notify)
                result = request.app.state.store.enqueue(
                    owner,
                    idempotency_key,
                    upload,
                    options_for(mode, save_assets),
                    model,
                    "original" + MEDIA_TYPES[media_type][0],
                    path,
                )
            finally:
                path.unlink(missing_ok=True)
        return JSONResponse(
            result.model_dump(mode="json"),
            status_code=202,
            headers={"Location": f"/v1/jobs/{result.job_id}", "Retry-After": "15"},
        )

    @app.get("/v1/jobs/{job_id}", response_model=JobStatus)
    async def job_status(
        job_id: str, request: Request, owner: Annotated[str, Depends(authorized)]
    ) -> JobStatus:
        store: Store = request.app.state.store
        return store.status(store.get_job(job_id, owner))

    def result_directory(request: Request, owner: str, job_id: str) -> Path:
        store: Store = request.app.state.store
        if not JOB_ID.fullmatch(job_id):
            raise Problem("job_not_found", "OCR job not found", 404)
        row = store.get_job(job_id, owner)
        if row["status"] != "succeeded":
            raise Problem("result_unavailable", "Only successful jobs have a result", 409)
        return store.job_path(job_id)

    @app.get("/v1/jobs/{job_id}/result", response_model=Result)
    async def result(
        job_id: str, request: Request, owner: Annotated[str, Depends(authorized)]
    ) -> FileResponse:
        directory = result_directory(request, owner, job_id)
        return FileResponse(directory / "result.json", media_type="application/json")

    @app.get("/v1/jobs/{job_id}/markdown", response_class=FileResponse)
    async def markdown(
        job_id: str, request: Request, owner: Annotated[str, Depends(authorized)]
    ) -> FileResponse:
        directory = result_directory(request, owner, job_id)
        return FileResponse(
            directory / "document.md", media_type="text/markdown", filename="document.md"
        )

    @app.get("/v1/jobs/{job_id}/assets/{name}", response_class=FileResponse)
    async def asset(
        job_id: str, name: str, request: Request, owner: Annotated[str, Depends(authorized)]
    ) -> FileResponse:
        directory = result_directory(request, owner, job_id)
        path = directory / name
        if not ASSET_NAME.fullmatch(name) or not path.is_file():
            raise Problem("asset_not_found", "OCR asset not found", 404)
        return FileResponse(path, media_type=ASSET_TYPES[path.suffix], filename=name)

    return app


async def receive(request: Request, settings: Settings) -> tuple[Path, str, int]:
    declared = request.headers.get("Content-Length")
    if declared is not None:
        if not re.fullmatch(r"[0-9]{1,14}", declared):
            raise Problem("invalid_content_length", "Invalid Content-Length", 400)
        if int(declared) > settings.max_input_bytes:
            raise Problem("input_too_large", "The input exceeds the service upload limit", 413)
    staging = settings.state_dir / "staging"
    require_space(staging, int(declared) if declared else 0, settings.min_free_bytes)
    digest, size = sha256(), 0
    fd, name = tempfile.mkstemp(prefix="upload-", suffix=".tmp", dir=staging)
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            async for chunk in request.stream():
                size += len(chunk)
                if size > settings.max_input_bytes:
                    raise Problem(
                        "input_too_large", "The input exceeds the service upload limit", 413
                    )
                if chunk:
                    require_space(staging, len(chunk), settings.min_free_bytes)
                    digest.update(chunk)
                    stream.write(chunk)
            if not size:
                raise Problem("empty_input", "A document body is required", 400)
            if declared is not None and size != int(declared):
                raise Problem(
                    "invalid_content_length", "Body length did not match Content-Length", 400
                )
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path, digest.hexdigest(), size
