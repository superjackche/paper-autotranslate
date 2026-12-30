"""Transactional queue, leases, publication gates, and durable stage receipts."""

import json
import os
import tempfile
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .identity import JOB_ID, canonical_json, output_key, validate_source
from .models import Idempotency, Job, Output, PublicationEvent, Request

TERMINAL_REQUESTS = {"done", "skipped", "cancelled", "failed"}
PUBLISHING_REQUESTS = {"queued", "publishing"}
STAGES = {"intake", "ocr", "translate", "render", "qa", "publish"}
STATUSES = {"running", "succeeded", "failed", "cancelled"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=value.tzinfo or timezone.utc)


def _now_text() -> str:
    return _now().isoformat()


def _archive_attempt(root: Path, job_id: str, attempt: int) -> None:
    """Move only volatile receipt/log files; source and checkpoints remain stable."""
    receipt = root / "receipts" / f"result-{attempt}.json"
    log = root / f"attempt-{attempt}.log"
    if not receipt.exists() and not log.exists():
        return
    destination = root / "attempts" / str(attempt)
    destination.mkdir(parents=True, exist_ok=True)
    for source in (receipt, log):
        if source.exists():
            os.replace(source, destination / source.name)
    directory = os.open(destination, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _valid_job(job_id: str) -> None:
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid job identity")


def read_checkpoint(root: Path, job_id: str, stage: str) -> dict[str, Any] | None:
    _valid_job(job_id)
    if stage not in STAGES:
        raise ValueError("Invalid checkpoint stage")
    path = Path(root) / "checkpoints" / f"{stage}.json"
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != "1.0":
        raise ValueError("Invalid checkpoint schema")
    if value.get("job_id") != job_id or value.get("stage") != stage:
        raise ValueError("Checkpoint identity mismatch")
    if value.get("status") != "succeeded":
        raise ValueError("Checkpoint is not completed")
    if not isinstance(value.get("input_sha256"), str) or not isinstance(value.get("artifact_sha256"), str):
        raise ValueError("Checkpoint hashes are missing")
    return value


def write_checkpoint(root: Path, job_id: str, stage: str, payload: dict[str, Any], **fields: Any) -> dict[str, Any]:
    _valid_job(job_id)
    if stage not in STAGES:
        raise ValueError("Invalid checkpoint stage")
    if not isinstance(payload, dict):
        raise TypeError("Checkpoint payload must be an object")
    value = {
        "schema_version": "1.0",
        "job_id": job_id,
        "stage": stage,
        "status": "succeeded",
        "input_sha256": fields.pop("input_sha256", ""),
        "artifact_sha256": fields.pop("artifact_sha256", ""),
        "heartbeat_at": fields.pop("heartbeat_at", _now_text()),
        **fields,
        "payload": payload,
    }
    if not value["input_sha256"] or not value["artifact_sha256"]:
        raise ValueError("Checkpoint hashes are required")
    _atomic_json(Path(root) / "checkpoints" / f"{stage}.json", value)
    return value


def read_receipt(root: Path, job_id: str, attempt: int) -> dict[str, Any] | None:
    _valid_job(job_id)
    if type(attempt) is not int or attempt < 1:
        raise ValueError("Invalid attempt")
    path = Path(root) / "receipts" / f"result-{attempt}.json"
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    required = {
        "schema_version", "job_id", "attempt", "stage", "status", "progress",
        "message", "heartbeat_at", "error", "outputs", "model_events",
    }
    if not required <= value.keys() or value.get("schema_version") != "1.0":
        return None
    if value.get("job_id") != job_id or value.get("attempt") != attempt:
        return None
    if value.get("stage") not in STAGES or value.get("status") not in STATUSES:
        return None
    if not isinstance(value["outputs"], dict) or not isinstance(value["model_events"], list):
        return None
    if not isinstance(value["error"], str) or not isinstance(value["message"], str):
        return None
    if value["status"] == "succeeded" and not value["outputs"]:
        return None
    return value


def write_receipt(
    root: Path, job_id: str, attempt: int, stage: str, status: str, **payload: Any
) -> dict[str, Any]:
    _valid_job(job_id)
    if type(attempt) is not int or attempt < 1:
        raise ValueError("Invalid attempt")
    if stage not in STAGES or status not in STATUSES:
        raise ValueError("Invalid receipt stage or status")
    path = Path(root) / "receipts" / f"result-{attempt}.json"
    if path.exists() and read_receipt(root, job_id, attempt) is None:
        raise ValueError("Corrupt attempt receipt")
    existing = read_receipt(root, job_id, attempt)
    if existing is not None and existing["status"] != "running":
        if existing["status"] != status or existing["stage"] != stage:
            raise ValueError("Attempt receipt is already terminal")
        return existing
    value = {
        "schema_version": "1.0",
        "job_id": job_id,
        "attempt": attempt,
        "stage": stage,
        "status": status,
        "progress": payload.pop("progress", 0),
        "message": payload.pop("message", ""),
        "heartbeat_at": payload.pop("heartbeat_at", _now_text()),
        "error": payload.pop("error", ""),
        "outputs": payload.pop("outputs", {}),
        "model_events": payload.pop("model_events", []),
        **payload,
    }
    if not isinstance(value["outputs"], dict) or not isinstance(value["model_events"], list):
        raise TypeError("Invalid receipt outputs/model_events")
    if status == "succeeded" and not value["outputs"]:
        raise ValueError("Successful receipt requires outputs")
    _atomic_json(path, value)
    return value


def checkpoint_hash(value: dict[str, Any]) -> str:
    from .identity import text_digest

    return text_digest(json.dumps(value, sort_keys=True, separators=(",", ":")))


def _epoch(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc)
    if value in (None, "", 0, 0.0):
        return _now()
    return datetime.fromtimestamp(float(value), timezone.utc)


def retry_delay(poll_seconds: int, failures: int) -> int:
    return min(900, poll_seconds * 2 ** min(max(failures, 1) - 1, 6))


def get_meta(session: Session, key: str, default: Any = None) -> Any:
    from .models import Meta

    row = session.get(Meta, key)
    return row.value if row else default


def set_meta(session: Session, key: str, value: Any) -> None:
    from .models import Meta

    row = session.get(Meta, key)
    if row is None:
        session.add(Meta(key=key, value=value))
    else:
        row.value = value


def enqueue(session: Session, keys: list[str]) -> None:
    if not isinstance(keys, list) or not 1 <= len(keys) <= 100:
        raise ValueError("Expected 1-100 Zotero attachment keys")
    now = _now()
    for key in keys:
        if not validate_source(key):
            raise ValueError("Invalid Zotero attachment key")
        if session.get(Request, key) is None:
            session.add(Request(source=key, state="waiting", next_at=now, created_at=now, updated_at=now))


def retry(session: Session, source: str) -> bool:
    if not validate_source(source):
        return False
    request = session.get(Request, source, with_for_update=True)
    if request is None or request.state not in {"failed", "cancelled", "skipped"}:
        return False
    request.state = "waiting"
    request.error = ""
    request.next_at = _now()
    request.retry_requested = True
    request.remote_attempts = 0
    request.updated_at = _now()
    return True


def claim_job(session: Session, job_id: str, now: datetime | None = None) -> tuple[int, datetime] | None:
    job = session.execute(select(Job).where(Job.id == job_id).with_for_update()).scalar_one_or_none()
    now = now or _now()
    if job is None or job.state != "ready" or _aware(job.next_at) > now:
        return None
    if not job.run_dir or not job.source_sha256 or not job.profile_hash:
        raise ValueError("Job identity is incomplete")
    job.state = "running"
    job.attempts += 1
    job.heartbeat_at = now
    job.lease_expires_at = now + timedelta(seconds=180)
    job.error = ""
    job.next_at = now
    return job.attempts, job.lease_expires_at


def claim_next(session: Session, lease_seconds: int = 180, now: datetime | None = None,
               max_parallel: int = 3) -> Job | None:
    now = now or _now()
    compare_now = now.replace(tzinfo=None) if session.bind.dialect.name == "sqlite" else now
    running = session.scalar(select(func.count()).select_from(Job).where(
        Job.state == "running", Job.error != "manual_review_required"
    ))
    if running >= max(1, int(max_parallel)):
        return None
    # A scheduler transaction holds the candidate row, then claim_job compares the
    # attempt number. This gives PostgreSQL SKIP LOCKED arbitration without a Python lock.
    candidates = list(
        session.execute(
            select(Job)
            .where(
                Job.state == "ready",
                Job.next_at <= compare_now,
                Job.source_sha256 != "",
                Job.profile_hash != "",
                Job.run_dir != "",
                Job.id.in_(select(Request.job_id).where(Request.state.in_(PUBLISHING_REQUESTS))),
            )
            .order_by(Job.created_at)
            .with_for_update(skip_locked=True)
        ).scalars()
    )
    if not candidates:
        return None
    short = bool(get_meta(session, "prefer_short", False))
    chosen = min(candidates, key=lambda j: (int(j.manifest.get("source_pages", 0)), j.created_at)) if short else candidates[0]
    claim = claim_job(session, chosen.id, now)
    if claim is None:
        return None
    chosen.lease_expires_at = now + timedelta(seconds=lease_seconds)
    set_meta(session, "prefer_short", not short)
    return chosen


def select_due(session: Session, limit: int = 20) -> list[Job]:
    now = _now()
    return list(
        session.execute(
            select(Job)
            .where(Job.state == "ready", Job.next_at <= now)
            .order_by(Job.created_at, Job.id)
            .with_for_update(skip_locked=True)
            .limit(limit)
        ).scalars()
    )


def recover_expired(
    session: Session,
    lease_seconds: int = 180,
    max_interrupted_attempts: int = 3,
    now: datetime | None = None,
    heartbeat_timeout_seconds: int = 120,
    unit_state: Callable[[Job], str] | None = None,
    stop_and_wait: Callable[[Job], None] | None = None,
) -> list[Job]:
    now = now or _now()
    jobs = list(
        session.execute(
            select(Job)
            .where(Job.state == "running", Job.lease_expires_at.is_not(None))
            .with_for_update(skip_locked=True)
        ).scalars()
    )
    for job in jobs:
        lease = _aware(job.lease_expires_at)
        if lease >= now - timedelta(seconds=lease_seconds):
            continue
        root = Path(job.run_dir) if job.run_dir else None
        if root is None or not root.is_absolute():
            continue
        try:
            receipt = read_receipt(root, job.id, job.attempts)
        except ValueError:
            receipt = None
        heartbeat_value = receipt.get("heartbeat_at") if receipt else None
        try:
            heartbeat_at = _aware(datetime.fromisoformat(heartbeat_value)) if heartbeat_value else job.heartbeat_at
        except (TypeError, ValueError):
            job.state = "failed"
            job.error = "Corrupt translation receipt heartbeat"
            job.lease_expires_at = None
            continue
        heartbeat_at = _aware(heartbeat_at) if heartbeat_at else None
        state = unit_state(job) if unit_state else "inactive"
        if state in {"active", "activating", "deactivating"}:
            if heartbeat_at is None or now - heartbeat_at <= timedelta(seconds=heartbeat_timeout_seconds):
                continue
            if stop_and_wait is None:
                continue
            stop_and_wait(job)
            state = unit_state(job) if unit_state else "inactive"
            if state in {"active", "activating", "deactivating"}:
                continue
        _archive_attempt(root, job.id, job.attempts)
        job.state = "ready"
        job.error = "Translation process interrupted"
        used = max(1, job.attempts - job.retry_base_attempt)
        job.next_at = now + timedelta(seconds=retry_delay(5, used))
        if used >= max_interrupted_attempts:
            job.state = "failed"
            job.error = "Translation attempt budget exhausted"
        job.lease_expires_at = None
        job.heartbeat_at = None
    session.flush()
    return [job for job in jobs if job.state != "running"]


def heartbeat(session: Session, job_id: str, attempt: int, lease_seconds: int = 180) -> bool:
    job = session.get(Job, job_id, with_for_update=True)
    now = _now()
    if job is None or job.state != "running" or job.attempts != attempt:
        return False
    job.heartbeat_at = now
    job.lease_expires_at = now + timedelta(seconds=lease_seconds)
    return True


def reconcile_receipt(session: Session, job: Job, receipt: dict[str, Any] | None) -> None:
    if job.state != "running":
        return
    if receipt is None:
        return
    if receipt["attempt"] != job.attempts:
        raise ValueError("Receipt attempt mismatch")
    if receipt["status"] == "running":
        return
    job.models = sorted({event.get("actual_model") for event in receipt["model_events"] if event.get("actual_model")})
    if receipt["status"] == "succeeded":
        if set(receipt["outputs"]) not in ({"mono"}, {"mono", "dual"}):
            raise ValueError("Receipt outputs are incomplete")
        job.state = "translated"
        job.stage = "qa"
        job.error = ""
    else:
        job.state = "failed"
        job.stage = receipt["stage"]
        job.error = receipt["error"] or "Translation attempt failed"


def reserve_idempotency(session: Session, key: str, request_sha256: str, job_id: str = "") -> str:
    existing = session.get(Idempotency, key, with_for_update=True)
    if existing is not None:
        if existing.request_sha256 != request_sha256:
            raise ValueError("idempotency_conflict")
        if job_id and existing.job_id != job_id:
            raise ValueError("idempotency_job_mismatch")
        return existing.job_id
    session.add(Idempotency(key=key, request_sha256=request_sha256, job_id=job_id))
    session.flush()
    return job_id


def request_state(session: Session, source: str, state: str, **values: Any) -> None:
    if state not in {"waiting", "queued", "publishing", "redo", "done", "failed", "skipped", "cancelled"}:
        raise ValueError("Invalid request state")
    request = session.get(Request, source, with_for_update=True)
    if request is None:
        raise KeyError(source)
    request.state = state
    request.updated_at = _now()
    for key, value in values.items():
        if not hasattr(request, key):
            raise ValueError(f"Unknown request field {key}")
        setattr(request, key, value)


def record_publication(
    session: Session, parent: str, job_id: str, kind: str, stage: str, status: str, detail: dict | None = None
) -> PublicationEvent:
    event = PublicationEvent(
        parent=parent, job_id=job_id, kind=kind, stage=stage, status=status, detail=detail or {}
    )
    session.add(event)
    session.flush()
    return event


def prepare_publication(session: Session, source: str, qa_report_sha256: str, required_kinds: list[str]) -> Job:
    if not required_kinds or set(required_kinds) - {"mono", "dual"}:
        raise ValueError("Invalid required outputs")
    request = session.get(Request, source, with_for_update=True)
    if request is None or request.state not in PUBLISHING_REQUESTS or not request.job_id:
        raise ValueError("Request is not publishable")
    job = session.get(Job, request.job_id, with_for_update=True)
    if job is None or job.state != "translated" or job.stage != "qa":
        raise ValueError("Job is not ready for publication")
    if job.qa_report_sha256 != qa_report_sha256 or job.qa_approved_at is None:
        raise ValueError("qa_not_approved")
    outputs = list(session.execute(select(Output).where(Output.job_id == job.id)).scalars())
    by_kind = {output.kind: output for output in outputs}
    if any(kind not in by_kind for kind in required_kinds):
        raise ValueError("Required output is missing")
    for kind in required_kinds:
        output = by_kind[kind]
        if not output.sha256:
            raise ValueError("Output hash is missing")
        if output.parent != (request.parent or "") or output.item_key != output_key(request.parent or "", job.id, kind):
            raise ValueError("Output identity mismatch")
    if "mono" in required_kinds and "dual" not in required_kinds:
        # Mono-only publication has no dual row and never claims a published pair.
        if "dual" in by_kind:
            raise ValueError("Mono-only request unexpectedly has a dual output")
        job.published_pair_sha256 = None
    else:
        if set(required_kinds) != {"mono", "dual"}:
            raise ValueError("Pair publication requires both outputs")
        job.published_pair_sha256 = canonical_json(
            {kind: by_kind[kind].sha256 for kind in ("mono", "dual")}
        )
    request.state = "publishing"
    job.stage = "publish"
    return job


def finish_publication(
    session: Session, source: str, verified_kinds: list[str], required_kinds: list[str]
) -> None:
    request = session.get(Request, source, with_for_update=True)
    if request is None or not request.job_id:
        raise ValueError("Request is missing")
    if set(verified_kinds) != set(required_kinds):
        raise ValueError("Publication is incomplete")
    for kind in verified_kinds:
        output = session.execute(
            select(Output).where(Output.job_id == request.job_id, Output.kind == kind).with_for_update()
        ).scalar_one_or_none()
        if output is None:
            raise ValueError("Published output is missing")
        output.state = "verified"
        output.published_at = _now()
    request.state = "done"
    request.remote_attempts = 0
    request.updated_at = _now()


def replace_redo_outputs(session: Session, source: str, previous_job: str) -> None:
    request = session.get(Request, source, with_for_update=True)
    if request is None or not request.job_id or request.state != "done":
        raise ValueError("New pair is not verified")
    job = session.get(Job, request.job_id, with_for_update=True)
    if job is None or not job.published_pair_sha256:
        raise ValueError("New pair is not verified")
    outputs = list(session.execute(select(Output).where(Output.job_id == previous_job)).scalars())
    if {output.kind for output in outputs if output.state == "verified"} != {"mono", "dual"}:
        raise ValueError("Previous pair is incomplete")
    for output in outputs:
        if output.state == "verified":
            output.state = "replaced"


class QueueService:
    def __init__(self, session_factory):
        self.sessions = session_factory

    def transaction(self, operation: Callable[[Session], Any]) -> Any:
        with self.sessions() as session:
            try:
                result = operation(session)
                session.commit()
                return result
            except Exception:
                session.rollback()
                raise

    def job_root(self, job: Job) -> Path:
        if not job.run_dir:
            raise ValueError("Job run_dir is missing")
        root = Path(job.run_dir)
        if not root.is_absolute():
            raise ValueError("Job run_dir must be absolute")
        return root

    def receipt(self, job: Job) -> dict[str, Any] | None:
        from .queue import read_receipt

        return read_receipt(self.job_root(job), job.id, job.attempts)
