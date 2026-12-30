"""FastAPI V4-compatible and versioned V5 API with transactional QA approval."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastapi import Request as FastAPIRequest, FastAPI, HTTPException
from fastapi import Request as HTTPRequest
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import Settings
from .db import session_scope
from .identity import canonical_json, output_key, v5_profile_hash, validate_source
from .identity import job_id as derive_job_id
from .ir import IRValidationError, resolve_artifact, sha256_file
from .models import (
    DispatchOutbox,
    Idempotency,
    Job,
    ModelEvent,
    Output,
    QAReport,
    Request,
    Translation,
)
from .queue import (
    enqueue,
    get_meta,
    reserve_idempotency,
    retry,
    retry_delay,
    set_meta,
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CreateJobRequest(StrictModel):
    source_key: str = Field(min_length=8, max_length=8)
    mode: Literal["translate", "redo-layout", "redo-translation", "preview"] = "translate"
    engine: Literal["auto", "paperlocale", "babeldoc"] = "auto"
    model_policy: Literal["primary", "quality", "preview"] = "quality"
    force: bool = False
    idempotency_key: str = Field(min_length=1, max_length=200)
    outputs: list[Literal["mono", "dual"]] = Field(default_factory=lambda: ["mono", "dual"], min_length=1)

    @field_validator("source_key")
    @classmethod
    def valid_source(cls, value: str) -> str:
        if not validate_source(value):
            raise ValueError("Invalid Zotero attachment key")
        return value

    @field_validator("outputs")
    @classmethod
    def unique_outputs(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("outputs must be a unique mono/dual subset")
        return value


class RetrySourceRequest(StrictModel):
    source: str


class JobActionRequest(StrictModel):
    pass


class RedoRequest(StrictModel):
    source_key: str = Field(min_length=8, max_length=8)

    @field_validator("source_key")
    @classmethod
    def valid_source(cls, value: str) -> str:
        if not validate_source(value):
            raise ValueError("Invalid Zotero attachment key")
        return value


class QAApproveRequest(StrictModel):
    report_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reviewed_by: str = Field(min_length=1, max_length=200)
    decision: Literal["approve", "reject"]
    notes: str = Field(default="", max_length=10000)


class EnqueueRequest(StrictModel):
    keys: list[str] = Field(min_length=1, max_length=100)


class PauseRequest(StrictModel):
    paused: bool = Field(strict=True)


def _backend_token(settings: Settings) -> str:
    if settings.backend_token_file is None:
        raise RuntimeError("Backend token file is required")
    token = settings.backend_token_file.read_text(encoding="utf-8").strip()
    if not token or settings.backend_token_file.stat().st_mode & 0o077:
        raise RuntimeError("Backend token file must be nonempty and mode 0600")
    return token


def create_app(settings: Settings | None = None, session_factory=None, *,
               zotero_remote=None, index_bridge=None) -> FastAPI:
    settings = settings or Settings()
    factory = session_factory
    token = _backend_token(settings)
    state: dict[str, Any] = {"sessions": factory}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal factory
        if factory is None:
            from .db import create_db_engine, create_session_factory
            factory = create_session_factory(create_db_engine(settings.database_url))
            state["sessions"] = factory
        coordinator = None
        threads = []
        if settings.coordinator_enabled:
            from .coordinator import create_coordinator
            coordinator_remote = zotero_remote or _source_fetcher()
            coordinator = create_coordinator(factory, settings, remote=coordinator_remote)
            coordinator.admit_waiting = _admit_waiting
            threads = [
                threading.Thread(target=coordinator.run_forever, kwargs={"publish_inline": False},
                                 name="paper-auto-coordinator", daemon=True),
                threading.Thread(target=coordinator.run_publisher,
                                 name="paper-auto-publisher", daemon=True),
            ]
            for thread in threads:
                thread.start()
            app.state.coordinator = coordinator
        try:
            yield
        finally:
            if coordinator is not None:
                coordinator.stop()
            for thread in threads:
                thread.join(timeout=10)

    app = FastAPI(title="Paper AutoTranslate V5", lifespan=lifespan)
    app.state.settings = settings
    app.state.sessions = state

    def sessions() -> Any:
        if state["sessions"] is None:
            raise RuntimeError("Database is not initialized")
        return state["sessions"]

    @contextmanager
    def transaction():
        with session_scope(sessions()) as session:
            yield session

    @app.middleware("http")
    async def security_headers(request: HTTPRequest, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/updates.json")
    def updates():
        feed = settings.state_dir / "releases" / "updates.json"
        if feed.is_file():
            try:
                return json.loads(feed.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return {"addons": {"paper-autotranslate@superjackche.github.io": {"updates": []}}}

    @app.get("/releases/{filename}")
    def release_xpi(filename: str):
        if not re.fullmatch(r"[A-Za-z0-9._-]+\.xpi", filename):
            raise HTTPException(404, "Release asset not found")
        target = settings.state_dir / "releases" / filename
        if not target.is_file():
            raise HTTPException(404, "Release asset not found")
        return FileResponse(target, media_type="application/x-xpinstall", filename=filename)

    def _job_root(job: Job) -> Path:
        if not job.run_dir:
            raise HTTPException(404, "Job artifacts are not available")
        root = Path(job.run_dir)
        if not root.is_absolute():
            raise HTTPException(422, "Invalid job artifact root")
        return root

    def _latest_report(session: Session, job_id: str, report_type: str = "final") -> QAReport | None:
        return session.execute(select(QAReport).where(
            QAReport.job_id == job_id, QAReport.report_type == report_type
        ).order_by(QAReport.created_at.desc()).limit(1)).scalar_one_or_none()

    def _qa_summary(session: Session, job: Job) -> dict:
        report = _latest_report(session, job.id) or _latest_report(session, job.id, "accepted")
        if report is None:
            path = _job_root(job) / "qa-report.json"
            if path.is_file():
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                    return {"status": value.get("status", "unknown"),
                            "report_sha256": sha256_file(path), "report_type": "final",
                            "url": f"/api/v1/jobs/{job.id}/qa"}
                except (OSError, ValueError):
                    pass
            return {"status": "pending", "report_sha256": job.qa_report_sha256,
                    "report_type": None, "url": None}
        return {"status": report.status, "report_sha256": report.sha256,
                "report_type": report.report_type, "url": f"/api/v1/jobs/{job.id}/qa"}

    def _translation_summary(session: Session, job: Job) -> dict:
        rows = session.execute(select(Translation).where(Translation.job_id == job.id)).scalars().all()
        requested = sorted({row.requested_model for row in rows})
        actual = sorted({row.actual_model for row in rows if row.actual_model})
        flags = sorted({flag for row in rows for flag in row.quality_flags})
        return {"requested_model": requested[0] if len(requested) == 1 else requested or None,
                "actual_model": actual[0] if len(actual) == 1 else actual or None,
                "requested_models": requested, "actual_models": actual,
                "model_evidence": [
                    {"occurrence_id": row.occurrence_id, "requested_model": row.requested_model,
                     "actual_model": row.actual_model, "route_reason": row.route_reason,
                     "quality_flags": row.quality_flags} for row in rows],
                "quality_flags": flags}

    def _artifact_urls(job: Job, session: Session) -> list[dict]:
        names = ["manifest.json", "segments.jsonl", "translations.jsonl", "glossary.json", "qa-report.json"]
        rows = session.execute(select(Output).where(Output.job_id == job.id)).scalars().all()
        names.extend(f"outputs/{'zh' if row.kind == 'mono' else 'bilingual'}.pdf" for row in rows)
        return [{"name": name, "url": f"/api/v1/jobs/{job.id}/artifacts/{quote(name, safe='/')}"}
                for name in names]

    def _job_view(session: Session, job: Job) -> dict:
        summary = _translation_summary(session, job)
        request = session.execute(select(Request).where(Request.job_id == job.id)).scalar_one_or_none()
        manifest = job.manifest if isinstance(job.manifest, dict) else {}
        return {
            "job_id": job.id, "state": job.state, "stage": job.stage,
            "engine": job.engine, "attempts": job.attempts, "error": job.error,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "next_at": job.next_at.isoformat() if job.next_at else None,
            "heartbeat_at": job.heartbeat_at.isoformat() if job.heartbeat_at else None,
            "models": job.models or [], **summary,
            "ocr": manifest.get("ocr") or manifest.get("ocr_models") or {},
            "qa": _qa_summary(session, job), "quality_flags": summary["quality_flags"],
            "outputs": [{"kind": row.kind, "state": row.state, "sha256": row.sha256,
                         "bytes": row.bytes, "pages": row.pages,
                         "url": f"/api/v1/jobs/{job.id}/artifacts/outputs/{'zh' if row.kind == 'mono' else 'bilingual'}.pdf"}
                        for row in session.execute(select(Output).where(
                            Output.job_id == job.id).order_by(Output.kind)).scalars()],
            "artifacts": _artifact_urls(job, session),
            "report_url": f"/api/v1/jobs/{job.id}/qa",
            "published_pair_sha256": job.published_pair_sha256,
            "source_key": request.source if request else None,
            "preview": manifest.get("mode") == "preview",
        }

    @app.middleware("http")
    async def authenticate(request: HTTPRequest, call_next):
        if request.url.path not in {"/healthz", "/updates.json"} and not request.url.path.startswith("/releases/"):
            expected = "Bearer " + token
            if not token or not hmac.compare_digest(request.headers.get("Authorization", ""), expected):
                return JSONResponse(status_code=401, content={"error": "Unauthorized"},
                                    headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)

    @app.get("/status")
    def status():
        with transaction() as session:
            requests = session.execute(select(Request, Job).outerjoin(
                Job, Request.job_id == Job.id).order_by(Request.updated_at.desc()).limit(200)).all()
            jobs = []
            rows = []
            for request, job in requests:
                if job is not None:
                    view = _job_view(session, job)
                    view["id"] = job.id
                    jobs.append(view)
                row = {"source": request.source, "parent": request.parent, "title": request.title,
                       "state": request.state, "job": request.job_id, "job_id": request.job_id,
                       "id": job.id if job else request.job_id,
                       "error": request.error, "updated": request.updated_at.timestamp(),
                       "redo_generation": request.redo_generation, "replaces_job": request.replaces_job,
                       "models": job.models if job else []}
                if job:
                    row.update({"stage": job.stage, "engine": job.engine,
                                **_translation_summary(session, job), "qa": _qa_summary(session, job),
                                "artifacts": _artifact_urls(job, session)})
                rows.append(row)
            counts = [{"state": state_name, "count": count} for state_name, count in session.execute(
                select(Request.state, func.count()).group_by(Request.state)).all()]
            return {"paused": get_meta(session, "paused", False), "initialized": True,
                    "queue_wait": get_meta(session, "queue_wait", ""),
                    "last_poll": get_meta(session, "last_poll"),
                    "worker_error": get_meta(session, "worker_error", ""),
                    "discovery_error": get_meta(session, "discovery_error", ""),
                    "requests": rows, "jobs": jobs, "counts": counts}

    @app.post("/enqueue")
    def enqueue_legacy(body: EnqueueRequest):
        with transaction() as session:
            try:
                enqueue(session, body.keys)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        return {"ok": True}

    @app.post("/pause")
    def pause(body: PauseRequest):
        with transaction() as session:
            set_meta(session, "paused", body.paused)
        return {"ok": True}

    @app.post("/retry")
    def retry_legacy(body: RetrySourceRequest):
        with transaction() as session:
            if not retry(session, body.source):
                raise HTTPException(400, "Only stopped requests can be retried")
        return {"ok": True}

    def _source_fetcher():
        if zotero_remote is not None:
            return zotero_remote
        if settings.zotero_credentials_file is None or settings.webdav_credentials_file is None:
            raise HTTPException(503, "Zotero source intake is not configured")
        from .publish.webdav import ZoteroDAV
        from .publish.zotero import ZoteroRemote
        zotero = json.loads(settings.zotero_credentials_file.read_text(encoding="utf-8"))
        dav = json.loads(settings.webdav_credentials_file.read_text(encoding="utf-8"))
        return ZoteroRemote(zotero["base_url"], zotero, dav=ZoteroDAV(dav["base_url"], dav))

    def _new_job(session: Session, source_key: str, mode: str, engine: str,
                 model_policy: str, outputs: list[str], force: bool,
                 redo_generation: int | None = None, replaces_job: str | None = None) -> Job:
        request = session.get(Request, source_key, with_for_update=True)
        if request is None:
            raise HTTPException(404, "Unknown source")
        previous = session.get(Job, request.job_id) if request.job_id else None
        if mode in {"redo-layout", "redo-translation"}:
            redo_generation = max(1, request.redo_generation + 1) if redo_generation is None else redo_generation
            replaces_job = (request.replaces_job or previous.id if previous else "") if replaces_job is None else replaces_job
        else:
            redo_generation = 0
            replaces_job = ""
        if mode == "translate" and not force and previous and previous.state == "translated":
            published = session.execute(select(Output).where(
                Output.job_id == previous.id, Output.state == "verified")).scalars().all()
            if published and request.state == "done":
                return previous
        redo_reference = None
        if mode in {"redo-layout", "redo-translation"} and previous and previous.state == "translated":
            old_root = Path(previous.run_dir)
            if not old_root.resolve().is_relative_to((settings.state_dir / "jobs").resolve()):
                raise HTTPException(409, "Previous job is outside the managed state directory")
            redo_reference = {"job_id": previous.id, "run_dir": str(old_root)}
        remote = _source_fetcher()
        if previous and previous.state == "translated" and mode in {"redo-layout", "redo-translation"}:
            old_root = Path(previous.run_dir)
            source_path = old_root / "source.pdf"
            if not source_path.is_file() or sha256_file(source_path) != previous.source_sha256:
                raise HTTPException(409, "Previous source snapshot is unavailable")
            data = source_path.read_bytes()
            source_sha = previous.source_sha256
            source_md5 = request.source_md5 or ""
            source_item = remote.item(source_key) or {}
        else:
            source_item = remote.item(source_key)
            if not source_item or source_item.get("deleted"):
                raise HTTPException(409, "Source is unavailable")
            filename = source_item.get("filename")
            if not isinstance(filename, str) or not filename:
                raise HTTPException(409, "Source filename is missing")
            if remote.dav is None:
                raise HTTPException(503, "Source DAV intake is not configured")
            data, source_md5 = remote.dav.source(source_key, filename)
            source_sha = hashlib.sha256(data).hexdigest()
        parent = source_item.get("parentItem") or None
        if parent is not None and (not validate_source(parent) or not remote.item(parent)):
            raise HTTPException(409, "Source parent is unavailable")
        legacy_standalone = (previous is not None and previous.engine == "legacy"
                             and parent is None and request.parent == source_key
                             and request.source_md5 == source_md5)
        if request.parent is not None and request.parent != parent and not legacy_standalone:
            raise HTTPException(409, "Source parent changed")
        remote.require_source(source_key, source_md5, parent)
        request.parent = parent
        request.title = source_item.get("title") or request.title
        request.source_md5 = source_md5
        profile = v5_profile_hash(source_sha, mode, engine, model_policy, outputs,
                                  request.redo_generation if redo_generation else 0)
        identity = derive_job_id(source_md5, profile, redo_generation, replaces_job)
        existing = session.get(Job, identity, with_for_update=True)
        if existing:
            if existing.run_dir and not (Path(existing.run_dir) / "source.pdf").is_file():
                existing_root = Path(existing.run_dir)
                existing_root.mkdir(parents=True, exist_ok=True)
                from .ir import atomic_write_bytes
                atomic_write_bytes(existing_root / "source.pdf", data)
            return existing
        now = datetime.now(timezone.utc)
        root = settings.state_dir / "jobs" / identity
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        from .ir import atomic_write_bytes, write_json
        atomic_write_bytes(root / "source.pdf", data)
        write_json(root / "manifest.json", {
            "schema_version": "1.0", "job_id": identity, "source_sha256": source_sha,
            "source_pages": 0, "profile_hash": profile, "engine": engine, "requested_engine": engine,
            "engine_versions": {}, "paperlocale_version": None, "ocr_models": {}, "glossary_version": "",
            "model_policy": model_policy, "created_at": now.isoformat(), "artifacts": [],
            "legacy": {"v4_job_id": previous.id if previous and previous.engine == "legacy" else None,
                       "v4_profile": None, "artifact_root": "jobs"},
            "mode": mode, "outputs": outputs, "source_key": source_key,
            "redo_reference": redo_reference,
            "index_policy": {
                "model_family": settings.model_family,
                "preferred_size_b": settings.preferred_size_b,
                "fallback_sizes_b": settings.fallback_sizes_b,
                "preview_sizes_b": settings.preview_sizes_b,
                "long_context_candidates": settings.long_context_candidates,
                "preferred_model_id": settings.preferred_model_id,
            },
            "font_policy": {"assets_root": "/opt/paper-auto-v5/assets/fonts",
                            "dpi": 144},
        })
        job = Job(id=identity, state="ready", stage="intake", source_sha256=source_sha,
                  profile_hash=profile, engine=engine if engine != "auto" else "paperlocale",
                  run_dir=str(root), manifest={"schema_version": "1.0", "job_id": identity,
                  "mode": mode, "model_policy": model_policy, "outputs": outputs,
                  "source_key": source_key, "artifacts": []},
                  created_at=now, next_at=now)
        session.add(job)
        request.job_id = identity
        request.state = "queued"
        request.error = ""
        request.updated_at = now
        request.redo_generation = redo_generation
        request.replaces_job = replaces_job
        for kind in outputs:
            parent = request.parent or ""
            session.add(Output(parent=parent, job_id=identity, kind=kind,
                               item_key=output_key(parent, identity, kind), state="planned"))
        session.add(DispatchOutbox(job_id=identity,
                                   target="paper-compat" if engine == "babeldoc" else "paper-job",
                                   command="start", state="pending"))
        session.flush()
        return job

    def _admit_waiting() -> None:
        from .publish.webdav import Conflict, Deferred

        now = datetime.now(timezone.utc)
        with transaction() as session:
            if get_meta(session, "paused", False):
                return
            request = session.execute(
                select(Request)
                .where(Request.state == "waiting", Request.next_at <= now)
                .order_by(Request.next_at, Request.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if request is None:
                return
            try:
                with session.begin_nested():
                    previous = session.get(Job, request.job_id) if request.job_id else None
                    if request.retry_requested and previous and previous.state == "failed" and (
                        previous.source_sha256 and previous.profile_hash and previous.run_dir
                    ):
                        _reset_failed_job(session, previous, request, now)
                        return
                    job = _new_job(session, request.source, "translate", "auto", "quality",
                                   ["mono", "dual"], False)
                    request.job_id = job.id
                    request.retry_requested = False
                    request.error = job.error
                    request.updated_at = now
                    if job.state == "translated" and job.published_pair_sha256:
                        request.state = "done"
                    elif job.state == "failed":
                        request.state = "failed"
                    else:
                        request.state = "queued"
            except (HTTPException, Deferred, Conflict, httpx.HTTPError, OSError, ValueError) as exc:
                request.remote_attempts += 1
                request.error = (str(exc.detail) if isinstance(exc, HTTPException)
                                 else type(exc).__name__)
                request.updated_at = now
                if isinstance(exc, Conflict) or request.remote_attempts >= 8:
                    request.state = "failed"
                else:
                    request.next_at = now + timedelta(seconds=retry_delay(
                        max(30, settings.poll_seconds), request.remote_attempts
                    ))

    @app.post("/api/v1/jobs", status_code=202)
    def create_job(body: CreateJobRequest):
        payload = body.model_dump(mode="json")
        request_sha = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
        try:
            with transaction() as session:
                existing = reserve_idempotency(session, body.idempotency_key, request_sha)
                if existing:
                    return {"job_id": existing, "state": "queued"}
                job = _new_job(session, body.source_key, body.mode, body.engine,
                               body.model_policy, body.outputs, body.force)
                reservation = session.get(Idempotency, body.idempotency_key, with_for_update=True)
                reservation.job_id = job.id
                session.flush()
                return {"job_id": job.id, "state": "queued"}
        except IntegrityError as exc:
            with transaction() as session:
                existing = session.get(Idempotency, body.idempotency_key)
                if existing and existing.request_sha256 == request_sha:
                    return {"job_id": existing.job_id, "state": "queued"}
            raise HTTPException(409, "idempotency_conflict") from exc
        except ValueError as exc:
            if str(exc) == "idempotency_conflict":
                raise HTTPException(409, "idempotency_conflict") from exc
            raise

    def _get_job(job_id: str) -> Job:
        if len(job_id) != 64 or any(char not in "0123456789abcdef" for char in job_id):
            raise HTTPException(404, "Job not found")
        with transaction() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise HTTPException(404, "Job not found")
            return job

    @app.get("/api/v1/jobs/{job_id}")
    def get_job(job_id: str):
        with transaction() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise HTTPException(404, "Job not found")
            return _job_view(session, job)

    @app.get("/api/v1/jobs/{job_id}/qa")
    def get_qa(job_id: str):
        with transaction() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise HTTPException(404, "Job not found")
            row = _latest_report(session, job.id) or _latest_report(session, job.id, "accepted")
            if row:
                return row.report
            try:
                return json.loads(resolve_artifact(_job_root(job), "qa-report.json").read_text(encoding="utf-8"))
            except (OSError, ValueError, IRValidationError):
                raise HTTPException(404, "QA report not available")

    @app.get("/api/v1/jobs/{job_id}/artifacts/{name:path}")
    def artifact(job_id: str, name: str):
        allowed = {"qa-report.json", "manifest.json", "segments.jsonl", "translations.jsonl",
                   "glossary.json", "outputs/zh.pdf", "outputs/bilingual.pdf"}
        if name not in allowed and name not in {"outputs/mono.pdf", "outputs/dual.pdf"}:
            raise HTTPException(404, "Artifact not found")
        if name == "outputs/mono.pdf":
            name = "outputs/zh.pdf"
        elif name == "outputs/dual.pdf":
            name = "outputs/bilingual.pdf"
        canonical_name = name
        with transaction() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise HTTPException(404, "Job not found")
            try:
                path = resolve_artifact(_job_root(job), name)
            except IRValidationError:
                raise HTTPException(404, "Artifact not found")
            if not path.is_file() and job.published_pair_sha256 and name.startswith("outputs/"):
                from .publish.local_outputs import read_verified

                kind = "mono" if name == "outputs/zh.pdf" else "dual"
                row = session.execute(select(Output).where(
                    Output.job_id == job.id, Output.kind == kind
                )).scalar_one_or_none()
                if row is None or row.state != "verified":
                    raise HTTPException(404, "Artifact not found")
                remote = _source_fetcher()
                try:
                    if remote.dav is None:
                        raise HTTPException(503, "WebDAV is not configured")
                    data = read_verified(remote.dav, row)
                except (OSError, RuntimeError, ValueError, httpx.HTTPError) as exc:
                    raise HTTPException(502, "Cannot verify WebDAV PDF") from exc
                finally:
                    if zotero_remote is None:
                        remote.close()
                return Response(data, media_type="application/pdf", headers={
                    "Content-Disposition": f'attachment; filename="{canonical_name}"'
                })
            if not path.is_file():
                raise HTTPException(404, "Artifact not found")
            media = "application/pdf" if name.endswith(".pdf") else (
                "application/x-ndjson" if name.endswith(".jsonl") else "application/json")
            return FileResponse(path, media_type=media, filename=canonical_name)

    @app.post("/api/v1/jobs/{job_id}/qa/approve")
    def approve_qa(job_id: str, body: QAApproveRequest):
        with transaction() as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None:
                raise HTTPException(404, "Job not found")
            final = _latest_report(session, job.id, "final")
            root = _job_root(job)
            path = root / "qa-report.json"
            report = final.report if final else None
            report_sha = final.sha256 if final else (
                sha256_file(path) if path.is_file() else None)
            if report is None and path.is_file():
                try:
                    report = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raise HTTPException(409, "qa_blocked")
            if report is None or report_sha != body.report_sha256:
                raise HTTPException(409, "qa_report_sha_mismatch")
            if body.decision == "approve" and (job.manifest.get("mode") == "preview"
                                               or job.manifest.get("preview") is True):
                raise HTTPException(409, "preview_jobs_cannot_be_published")
            if body.decision == "approve" and report.get("status") != "manual_review":
                raise HTTPException(409, "only_manual_review_can_be_approved")
            output_sha = report.get("output_sha256")
            if not output_sha or not isinstance(output_sha, str):
                raise HTTPException(409, "qa_output_sha_missing")
            outputs = session.execute(select(Output).where(Output.job_id == job.id)).scalars().all()
            if not outputs or output_sha != hashlib.sha256(canonical_json({
                    row.kind: row.sha256 for row in outputs if row.sha256}).encode()).hexdigest():
                raise HTTPException(409, "qa_output_sha_mismatch")
            for output in outputs:
                output_path = root / f"outputs/{'zh' if output.kind == 'mono' else 'bilingual'}.pdf"
                if not output.sha256 or not output_path.is_file() or sha256_file(output_path) != output.sha256:
                    raise HTTPException(409, "qa_output_sha_mismatch")
            accepted_report = {**report, "status": "passed" if body.decision == "approve" else "blocked",
                               "blocking_errors": report.get("blocking_errors", []) +
                               ([] if body.decision == "approve" else ["manual_review_rejected"]),
                               "approval": {"report_sha256": body.report_sha256,
                                            "output_sha256": output_sha,
                                            "reviewed_by": body.reviewed_by,
                                            "decision": body.decision, "notes": body.notes}}
            accepted_bytes = (json.dumps(accepted_report, ensure_ascii=False, indent=2) + "\n").encode()
            accepted_sha = hashlib.sha256(accepted_bytes).hexdigest()
            now = datetime.now(timezone.utc)
            session.add(QAReport(job_id=job.id, report_type="accepted", created_at=now,
                                 status="passed" if body.decision == "approve" else "blocked",
                                 report=accepted_report, artifact_path="qa-report.json", sha256=accepted_sha))
            if body.decision == "approve":
                job.state = "translated"
                job.qa_report_sha256 = body.report_sha256
                job.qa_approved_at = now
                job.stage = "publish"
                job.error = ""
            else:
                job.state = "failed"
                job.stage = "qa"
                job.error = "manual_review_rejected"
            session.flush()
            request = session.execute(select(Request).where(Request.job_id == job.id)).scalar_one_or_none()
            if request and request.state not in {"done", "cancelled"}:
                request.state = "publishing" if body.decision == "approve" else "failed"
                request.error = "" if body.decision == "approve" else "manual_review_rejected"
                request.updated_at = now
                request.next_at = now
        return {"ok": True, "job_id": job_id, "decision": body.decision,
                "report_sha256": body.report_sha256}

    def _cancel_dispatch(session: Session, job_id: str) -> None:
        existing = session.execute(select(DispatchOutbox).where(
            DispatchOutbox.job_id == job_id).with_for_update()).scalar_one_or_none()
        if existing is not None:
            existing.command = "stop"
            existing.state = "pending"
            existing.dispatched_at = None
        else:
            session.add(DispatchOutbox(job_id=job_id, target="paper-job", command="stop",
                                       state="pending"))

    @app.post("/api/v1/jobs/{job_id}/cancel")
    def cancel_job(job_id: str):
        with transaction() as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None:
                raise HTTPException(404, "Job not found")
            request = session.execute(select(Request).where(Request.job_id == job.id)).scalar_one_or_none()
            if request is None:
                raise HTTPException(404, "Request not found")
            if job.state in {"ready", "translated"} and job.stage != "publish":
                job.state = "failed"
                job.error = "cancelled"
                request.state = "cancelled"
                request.updated_at = datetime.now(timezone.utc)
                _cancel_dispatch(session, job.id)
                return {"state": "cancelled"}
            if job.state == "running":
                _cancel_dispatch(session, job.id)
                return {"state": "cancellation_requested"}
            raise HTTPException(409, "Job cannot be cancelled in its current state")

    def _reset_failed_job(session: Session, job: Job, request: Request, now: datetime) -> None:
        job.state = "ready"
        job.stage = "intake"
        job.error = ""
        job.lease_expires_at = None
        job.heartbeat_at = None
        job.retry_base_attempt = job.attempts
        job.next_at = now
        request.state = "queued"
        request.error = ""
        request.retry_requested = False
        request.updated_at = now
        request.next_at = now
        dispatch = session.execute(select(DispatchOutbox).where(
            DispatchOutbox.job_id == job.id).with_for_update()).scalar_one_or_none()
        target = "paper-compat" if job.engine == "babeldoc" else "paper-job"
        if dispatch is None:
            session.add(DispatchOutbox(job_id=job.id, target=target, command="start"))
        else:
            dispatch.target = target
            dispatch.command = "start"
            dispatch.state = "pending"
            dispatch.dispatched_at = None

    @app.post("/api/v1/jobs/{job_id}/retry")
    def retry_job(job_id: str):
        with transaction() as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None:
                raise HTTPException(404, "Job not found")
            if job.state not in {"failed"}:
                raise HTTPException(409, "Only failed jobs can be retried")
            if not job.source_sha256 or not job.profile_hash or not job.run_dir:
                raise HTTPException(409, "Source identity is incomplete")
            request = session.execute(select(Request).where(
                Request.job_id == job.id).with_for_update()).scalar_one_or_none()
            if request is None:
                raise HTTPException(409, "Job is no longer the current request")
            _reset_failed_job(session, job, request, datetime.now(timezone.utc))
            return {"job_id": job.id, "state": "queued"}

    @app.post("/api/v1/redo/primary", status_code=202)
    def redo_primary(body: RedoRequest):
        with transaction() as session:
            request = session.get(Request, body.source_key, with_for_update=True)
            if request is None or not request.job_id:
                raise HTTPException(404, "Source has no job")
            previous = session.get(Job, request.job_id)
            if previous is None or previous.state != "translated":
                raise HTTPException(409, "Previous job is not translated")
            job = _new_job(session, body.source_key, "redo-translation", "paperlocale", "primary",
                           ["mono", "dual"], True, max(1, request.redo_generation + 1),
                           request.replaces_job or previous.id)
            return {"job_id": job.id, "state": "queued"}

    @app.get("/api/v1/models")
    def models():
        if index_bridge is None:
            catalog = {"family": "Index-Translate", "candidates": [], "status": "not_configured"}
        else:
            try:
                catalog = index_bridge.models()
            except Exception as exc:
                raise HTTPException(503, "model_catalog_unavailable") from exc
        with transaction() as session:
            counts = [{"requested_model": row.requested_model, "actual_model": row.actual_model,
                       "status": row.status, "count": row.count}
                      for row in session.execute(select(ModelEvent.requested_model, ModelEvent.actual_model,
                                                        ModelEvent.status, func.count().label("count"))
                                                .group_by(ModelEvent.requested_model, ModelEvent.actual_model,
                                                          ModelEvent.status)).all()]
        return {**catalog, "actual_model_counts": counts}

    @app.post("/api/v1/documents", status_code=202)
    async def submit_document(
        request: FastAPIRequest,
        title: str = "",
        engine: str = "auto",
        outputs: str = "mono,dual",
        model_policy: str = "auto",
    ):
        """Accept a standalone PDF upload without requiring Zotero or WebDAV."""
        data = await request.body()
        if not data or not data.lstrip().startswith(b"%PDF-"):
            raise HTTPException(400, "Request body must be a valid PDF document")
        if len(data) > 200 * 1024 * 1024:
            raise HTTPException(413, "PDF exceeds 200 MiB size limit")
        output_list = [o.strip() for o in outputs.split(",") if o.strip() in {"mono", "dual"}]
        if not output_list:
            output_list = ["mono", "dual"]
        if engine not in {"auto", "paperlocale", "babeldoc"}:
            raise HTTPException(400, "Invalid engine")

        source_sha = hashlib.sha256(data).hexdigest()
        source_md5 = hashlib.md5(data).hexdigest()
        source_key = f"doc-{source_sha[:16]}"
        clean_title = (title or source_key).strip()[:200]
        now = datetime.now(timezone.utc)
        profile = v5_profile_hash(source_sha, "translate", engine, model_policy, output_list, 0)
        identity = derive_job_id(source_md5, profile, 0, "")

        with transaction() as session:
            req_row = session.get(Request, source_key, with_for_update=True)
            if req_row is None:
                req_row = Request(
                    source=source_key,
                    parent=None,
                    title=clean_title,
                    state="queued",
                    job_id=identity,
                    source_md5=source_md5,
                    created_at=now,
                    updated_at=now,
                )
                session.add(req_row)
            existing = session.get(Job, identity, with_for_update=True)
            if existing is not None:
                return {"job_id": existing.id, "source_key": source_key, "state": existing.state}

            root = settings.state_dir / "jobs" / identity
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            from .ir import atomic_write_bytes, write_json

            atomic_write_bytes(root / "source.pdf", data)
            write_json(root / "manifest.json", {
                "schema_version": "1.0", "job_id": identity, "source_sha256": source_sha,
                "source_pages": 0, "profile_hash": profile, "engine": engine, "requested_engine": engine,
                "engine_versions": {}, "paperlocale_version": None, "ocr_models": {}, "glossary_version": "",
                "model_policy": model_policy, "created_at": now.isoformat(), "artifacts": [],
                "legacy": {"v4_job_id": None, "v4_profile": None, "artifact_root": "jobs"},
                "mode": "translate", "outputs": output_list, "source_key": source_key,
                "title": clean_title, "redo_reference": None,
                "index_policy": {
                    "model_family": settings.model_family,
                    "preferred_size_b": settings.preferred_size_b,
                    "fallback_sizes_b": settings.fallback_sizes_b,
                    "preview_sizes_b": settings.preview_sizes_b,
                    "long_context_candidates": settings.long_context_candidates,
                    "preferred_model_id": settings.preferred_model_id,
                },
                "font_policy": {"assets_root": "/opt/paper-auto-v5/assets/fonts", "dpi": 144},
            })
            job = Job(
                id=identity, state="ready", stage="intake", source_sha256=source_sha,
                profile_hash=profile, engine=engine if engine != "auto" else "paperlocale",
                run_dir=str(root),
                manifest={"schema_version": "1.0", "job_id": identity, "mode": "translate",
                          "model_policy": model_policy, "outputs": output_list,
                          "source_key": source_key, "title": clean_title, "artifacts": []},
                created_at=now, next_at=now,
            )
            session.add(job)
            req_row.job_id = identity
            req_row.title = clean_title
            req_row.state = "queued"
            req_row.updated_at = now
        return {"job_id": identity, "source_key": source_key, "state": "queued"}

    def _opds_entries(session: Session) -> list[dict]:
        jobs = session.execute(
            select(Job).where(Job.state.in_(("translated", "published", "done"))).order_by(Job.created_at.desc())
        ).scalars().all()
        req_by_job = {
            r.job_id: r for r in session.execute(select(Request).where(Request.job_id.is_not(None))).scalars().all()
        }
        items = []
        for job in jobs:
            req = req_by_job.get(job.id)
            manifest = job.manifest if isinstance(job.manifest, dict) else {}
            title = (req.title if req and req.title else None) or manifest.get("title") or manifest.get("source_key") or job.id[:12]
            root = Path(job.run_dir) if job.run_dir else None
            avail = []
            if root and (root / "outputs/zh.pdf").is_file():
                avail.append("outputs/zh.pdf")
            if root and (root / "outputs/bilingual.pdf").is_file():
                avail.append("outputs/bilingual.pdf")
            if not avail and job.published_pair_sha256:
                avail = ["outputs/zh.pdf", "outputs/bilingual.pdf"]
            items.append({
                "job_id": job.id,
                "source_key": manifest.get("source_key") or (req.source if req else ""),
                "title": title,
                "engine": job.engine,
                "models": job.models or [],
                "source_sha256": job.source_sha256,
                "created_at": job.created_at,
                "updated_at": (req.updated_at if req else job.created_at),
                "available_outputs": avail or ("outputs/zh.pdf", "outputs/bilingual.pdf"),
            })
        return items

    @app.get("/opds")
    @app.get("/opds/feed.xml")
    def opds_catalog(request: FastAPIRequest, q: str = ""):
        from .opds import build_opds_feed

        with transaction() as session:
            entries = _opds_entries(session)
        base_url = str(request.base_url).rstrip("/")
        xml_bytes = build_opds_feed(entries, base_url=base_url, query=q)
        return Response(
            content=xml_bytes,
            media_type="application/atom+xml;profile=opds-catalog;kind=acquisition;charset=utf-8",
        )

    @app.get("/api/v1/jobs/{job_id}/csl.json")
    def job_csl_json(job_id: str):
        from .opds import build_csl_json

        with transaction() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise HTTPException(404, "Job not found")
            req = session.execute(select(Request).where(Request.job_id == job.id)).scalar_one_or_none()
            manifest = job.manifest if isinstance(job.manifest, dict) else {}
            title = (req.title if req and req.title else None) or manifest.get("title") or manifest.get("source_key") or job.id[:12]
            record = build_csl_json({
                "job_id": job.id,
                "source_key": manifest.get("source_key") or "",
                "title": title,
                "engine": job.engine,
                "source_sha256": job.source_sha256,
                "created_at": job.created_at,
            })
        return Response(
            content=json.dumps(record, ensure_ascii=False),
            media_type="application/vnd.citationstyles.csl+json",
        )

    @app.get("/api/v1/source")
    def source():
        path = settings.source_archive
        if not path.is_absolute() or not path.is_file():
            raise HTTPException(404, "Source offer is not available")
        return FileResponse(path, media_type="application/gzip",
                            filename="paper-auto-v5-source.tar.gz")

    return app
