"""Host-side coordination of durable queue, receipts, dispatch and publication."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import fitz
import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .dispatch import write_spool
from .identity import JOB_ID as JOB_ID_RE
from .identity import canonical_json, output_key, redo_delay
from .ir import (
    IRValidationError,
    read_jsonl,
    resolve_artifact,
    sha256_file,
    validate_segment,
    validate_translation,
    write_json,
)
from .models import (
    Job,
    ModelEvent,
    Output,
    QAReport,
    Request,
    Segment,
    Translation,
)
from .queue import (
    _aware,
    _now,
    heartbeat,
    read_receipt,
    record_publication,
    request_state,
    retry_delay,
)
from .scheduler import Scheduler

MAX_REMOTE_ATTEMPTS = 5
PREVIEW_MODES = {"preview"}
UNIT_STATES = {"active", "activating", "reloading", "inactive", "failed", "deactivating", "unknown"}
_ACTIVE_UNITS = {"active", "activating", "reloading"}
_TARGETS = {"paper-job", "paper-compat"}


def _epoch(value: Any, default: datetime | None = None) -> datetime:
    if isinstance(value, datetime):
        return _aware(value)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, str) and value:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return _aware(parsed)
    return default or _now()


def _models_from_events(events: Iterable[dict]) -> list[str]:
    return sorted({str(event["actual_model"]) for event in events if event.get("actual_model")})


def _event_key(value: dict) -> str:
    """Identify one provider invocation without a coordinator-only event ID."""
    return canonical_json(
        {
            key: value.get(key)
            for key in (
                "batch_id",
                "occurrence_id",
                "segment_id",
                "target_sha256",
                "requested_model",
                "actual_model",
                "status",
                "provider",
                "source_sha256",
                "translation_sha256",
                "created_at",
                "route_reason",
                "evidence",
            )
        }
    )


def _pdf_pages(path: Path) -> int:
    with fitz.open(path) as document:
        return document.page_count


class UnitStatus:
    """Read the host shim's ActiveState snapshot; job containers never run systemctl."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _states(self) -> dict[str, dict[str, str]]:
        try:
            if self.path.is_symlink() or not self.path.is_file():
                return {}
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return {}
        if not isinstance(value, dict):
            return {}
        raw = value.get("units", value)
        if not isinstance(raw, dict):
            return {}
        states: dict[str, dict[str, str]] = {}
        for job_id, item in raw.items():
            if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
                continue
            if isinstance(item, str):
                target, state = "paper-job", item
            elif isinstance(item, dict):
                target, state = item.get("target"), item.get("state")
            else:
                continue
            if target in _TARGETS and state in UNIT_STATES:
                states[f"{target}:{job_id}"] = {"target": target, "state": state}
        return states

    def active(self, job_id: str, target: str = "paper-job") -> bool:
        return self._states().get(f"{target}:{job_id}", {}).get("state") in _ACTIVE_UNITS

    def state(self, job_id: str, target: str = "paper-job") -> str:
        return self._states().get(f"{target}:{job_id}", {}).get("state", "unknown")

    def stop_and_wait(self, job_id: str, target: str = "paper-job") -> None:
        # The Coordinator writes a whitelisted stop request; the host shim owns
        # systemctl and waits for the unit to exit before recording inactive.
        write_spool(self.path.parent, {"job_id": job_id, "target": target, "command": "stop"})



def _sanitize_pg(value: Any) -> Any:
    """Strip NUL (0x00) bytes disallowed in PostgreSQL text/JSON columns.

    On-disk JSONL artifacts and all SHA-256 digests stay untouched; only the
    PostgreSQL projection removes NUL bytes so PDF glyph text carrying U+0000
    cannot crash coordinator receipt ingestion.
    """
    if isinstance(value, str):
        return value.replace("\x00", "") if "\x00" in value else value
    if isinstance(value, list):
        return [_sanitize_pg(item) for item in value]
    if isinstance(value, dict):
        return {
            (_sanitize_pg(k) if isinstance(k, str) else k): _sanitize_pg(v)
            for k, v in value.items()
        }
    return value


class Coordinator:
    def __init__(self, session_factory, settings, units, remote=None, publish: bool = True):
        self.sessions = session_factory
        self.settings = settings
        self.units = units
        self.remote = remote
        self.publish_enabled = bool(publish) and remote is not None
        self.scheduler = Scheduler(
            session_factory,
            units,
            Path(settings.state_dir),
            max_interrupted_attempts=settings.max_interrupted_attempts,
            poll_seconds=settings.poll_seconds,
            lease_seconds=settings.lease_seconds,
            max_parallel=settings.max_parallel_jobs,
        )
        self.dispatch_dir = Path(settings.dispatch_dir)
        self._stop = threading.Event()
        self.admit_waiting: Callable[[], None] | None = None

    def _root(self, job: Job) -> Path:
        if not job.run_dir:
            raise IRValidationError("Job run_dir is missing")
        root = Path(job.run_dir)
        if not root.is_absolute():
            raise IRValidationError("Job run_dir must be absolute")
        return root

    @staticmethod
    def _required_kinds(job: Job) -> list[str]:
        kinds = job.manifest.get("outputs", ["mono", "dual"])
        if not isinstance(kinds, list) or not kinds or set(kinds) - {"mono", "dual"}:
            raise IRValidationError("Invalid manifest outputs")
        return kinds

    @staticmethod
    def _request(session: Session, job: Job) -> Request | None:
        return session.execute(select(Request).where(Request.job_id == job.id)).scalar_one_or_none()

    def resource_available(self) -> bool:
        minimum_bytes = self.settings.min_free_bytes
        minimum_memory = self.settings.min_available_memory_bytes
        if minimum_bytes or minimum_memory:
            target = Path(self.settings.state_dir)
            while not target.exists() and target != target.parent:
                target = target.parent
            usage = shutil.disk_usage(target)
            if usage.free < minimum_bytes:
                return False
        if minimum_memory:
            try:
                info = Path("/proc/meminfo").read_text(encoding="ascii")
            except OSError:
                return False
            values = {}
            for line in info.splitlines():
                key, _, value = line.partition(":")
                if key in {"MemAvailable", "MemFree", "Buffers", "Cached"}:
                    values[key] = int(value.strip().split()[0]) * 1024
            available = values.get(
                "MemAvailable",
                values.get("MemFree", 0) + values.get("Buffers", 0) + values.get("Cached", 0),
            )
            if available < minimum_memory:
                return False
        return True

    def _reconcile_dispatch(self) -> None:
        for request in self.scheduler.reconstruct_spool(self.dispatch_dir):
            job_id = request["job_id"]
            pending = self.dispatch_dir / f"{job_id}.json"
            receipt_path = self.dispatch_dir / "dispatched" / f"{job_id}.receipt"
            receipt = None
            if receipt_path.is_file() and not receipt_path.is_symlink():
                try:
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, UnicodeDecodeError):
                    pass
            if (isinstance(receipt, dict)
                    and all(receipt.get(key) == value for key, value in request.items())
                    and receipt.get("attempt") == request.get("attempt")):
                self.scheduler.complete_dispatch(job_id, request)
                continue
            if pending.exists():
                continue
            if request.get("attempt") and request["command"] in {"start", "restart"}:
                with self.sessions() as session:
                    job = session.get(Job, job_id)
                    root = self._root(job)
                    write_json(root / "dispatch-attempt.json", {"attempt": request["attempt"]})
            write_spool(self.dispatch_dir, request)

    def _replace_rows(
        self, session: Session, model, rows: Iterable[dict], fields: tuple[str, ...]
    ) -> None:
        values = list(rows)
        session.execute(delete(model).where(model.job_id == values[0]["job_id"]))
        session.add_all([
            model(**{field: _sanitize_pg(row[field]) for field in fields})
            for row in values
        ])

    def _load_artifacts(self, session: Session, job: Job, root: Path) -> dict[str, Any]:
        manifest = json.loads(resolve_artifact(root, "manifest.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("job_id") != job.id:
            raise IRValidationError("Manifest identity mismatch")
        if manifest.get("source_sha256") != job.source_sha256:
            raise IRValidationError("Manifest source mismatch")
        session.flush()
        segments = [
            {
                **row,
                "job_id": job.id,
                "source_sha256": row["document_sha256"],
                "pages": sorted({location["page"] for location in row["locations"]}),
                "regions": row["locations"],
            }
            for row in read_jsonl(resolve_artifact(root, "segments.jsonl"))
        ]
        translations = [
            {**row, "job_id": job.id}
            for row in read_jsonl(resolve_artifact(root, "translations.jsonl"))
        ]
        if not segments:
            raise IRValidationError("No canonical segments")
        segment_occurrences = set()
        for row in segments:
            validate_segment(row)
            if row["document_sha256"] != job.source_sha256:
                raise IRValidationError("Segment source mismatch")
            if row["occurrence_id"] in segment_occurrences:
                raise IRValidationError("Duplicate segment occurrence")
            segment_occurrences.add(row["occurrence_id"])
        translation_occurrences = set()
        for row in translations:
            validate_translation(row)
            if row["document_sha256"] != job.source_sha256:
                raise IRValidationError("Translation source mismatch")
            if row["occurrence_id"] in translation_occurrences:
                raise IRValidationError("Duplicate translation occurrence")
            if row["occurrence_id"] not in segment_occurrences:
                raise IRValidationError("Translation occurrence has no segment")
            translation_occurrences.add(row["occurrence_id"])
        report_path = resolve_artifact(root, "qa-report.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if not isinstance(report, dict) or report.get("status") not in {
            "passed",
            "blocked",
            "manual_review",
        }:
            raise IRValidationError("Invalid QA report")
        return {
            "manifest": manifest,
            "segments": segments,
            "translations": translations,
            "report": report,
            "report_sha256": sha256_file(report_path),
        }

    def _store_artifacts(self, session: Session, job: Job, artifacts: dict) -> None:
        self._replace_rows(
            session,
            Segment,
            artifacts["segments"],
            (
                "job_id",
                "occurrence_id",
                "segment_id",
                "kind",
                "source",
                "source_sha256",
                "pages",
                "regions",
                "protected_objects",
                "font_style",
            ),
        )
        self._replace_rows(
            session,
            Translation,
            [{**row, "updated_at": _epoch(row["updated_at"])} for row in artifacts["translations"]],
            (
                "job_id",
                "occurrence_id",
                "segment_id",
                "target",
                "provider",
                "requested_model",
                "actual_model",
                "route_reason",
                "validation_status",
                "quality_flags",
                "translation_sha256",
                "updated_at",
            ),
        )
        events = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted((self._root(job) / "model-events").glob("*.json"))
            if path.is_file() and not path.is_symlink()
        ]
        occurrences = []
        for event in events:
            if not isinstance(event, dict):
                raise IRValidationError("Invalid model event")
            if set(event) == {"events"}:
                batch = event["events"]
            elif not event.get("status"):
                raise IRValidationError("Invalid model event")
            else:
                batch = event.get("occurrences", [event])
            if not isinstance(batch, list):
                raise IRValidationError("Invalid model event occurrences")
            for row in batch:
                if not isinstance(row, dict) or not row.get("status"):
                    raise IRValidationError("Invalid model event occurrence")
                occurrences.append({
                    **row,
                    "batch_id": event.get("batch_id") or row.get("batch_id")
                    or (row.get("model_event") or {}).get("batch_id"),
                    "created_at": row.get("created_at") or event.get("created_at"),
                })
        unique = {_event_key(event): event for event in occurrences}
        rows = [
            ModelEvent(
                job_id=job.id,
                occurrence_id=event.get("occurrence_id"),
                requested_model=event.get("requested_model"),
                actual_model=event.get("actual_model"),
                status=str(event["status"]),
                latency_ms=event.get("latency_ms"),
                created_at=_epoch(event.get("created_at")),
            )
            for event in unique.values()
        ]
        session.execute(delete(ModelEvent).where(ModelEvent.job_id == job.id))
        session.add_all(rows)

    def _upsert_outputs(self, session: Session, job: Job, receipt: dict, root: Path) -> None:
        request = self._request(session, job)
        parent = (request.parent if request else job.manifest.get("parent")) or ""
        required = set(self._required_kinds(job))
        if set(receipt["outputs"]) != required:
            raise IRValidationError("Receipt outputs do not match manifest")
        for kind, digest in receipt["outputs"].items():
            if not isinstance(digest, str) or len(digest) != 64:
                raise IRValidationError("Invalid output hash")
            relative = f"outputs/{'zh' if kind == 'mono' else 'bilingual'}.pdf"
            path = resolve_artifact(root, relative)
            if sha256_file(path) != digest:
                raise IRValidationError("Output hash mismatch")
            output = session.execute(
                select(Output).where(Output.job_id == job.id, Output.kind == kind).with_for_update()
            ).scalar_one_or_none()
            if output is None:
                output = Output(
                    parent=parent,
                    job_id=job.id,
                    kind=kind,
                    item_key=output_key(parent, job.id, kind),
                )
                session.add(output)
            if output.parent != parent or output.item_key != output_key(parent, job.id, kind):
                raise IRValidationError("Output identity mismatch")
            # Already-verified rows are immutable evidence; partial publication
            # never rewinds their state or published_at.
            if output.state != "verified":
                output.sha256 = digest
                output.bytes = path.stat().st_size
                output.pages = _pdf_pages(path)
                output.mtime_ms = path.stat().st_mtime_ns // 1_000_000
                output.state = "planned"

    def _reconcile_one(self, session: Session, job: Job) -> None:
        if job.state != "running" or job.error == "manual_review_required":
            return
        root = self._root(job)
        path = root / "receipts" / f"result-{job.attempts}.json"
        try:
            receipt = read_receipt(root, job.id, job.attempts)
        except ValueError:
            receipt = None
        request = self._request(session, job)
        if path.exists() and receipt is None:
            job.state, job.stage = "failed", "qa"
            job.error = "Corrupt translation attempt receipt"
            job.lease_expires_at = None
            if request:
                request_state(session, request.source, "failed", error=job.error)
            return
        if receipt is None:
            return
        heartbeat_at = _epoch(receipt.get("heartbeat_at"))
        age = (_now() - heartbeat_at).total_seconds()
        if age <= self.settings.heartbeat_timeout_seconds and receipt["status"] == "running":
            job.stage = receipt["stage"]
            heartbeat(session, job.id, job.attempts, self.settings.lease_seconds)
            return
        if receipt["status"] == "running":
            return  # expired recovery is owned by Scheduler/recover_expired
        if receipt["status"] != "succeeded":
            job.state, job.stage = "failed", receipt["stage"]
            job.error = receipt["error"] or "Translation attempt failed"
            job.lease_expires_at = None
            job.models = _models_from_events(receipt.get("model_events", []))
            if request:
                request_state(session, request.source, "failed", error=job.error)
            return
        artifacts = self._load_artifacts(session, job, root)
        with session.no_autoflush:
            self._store_artifacts(session, job, artifacts)
            self._upsert_outputs(session, job, receipt, root)
        session.execute(
            delete(QAReport).where(QAReport.job_id == job.id, QAReport.report_type == "final")
        )
        session.add(
            QAReport(
                job_id=job.id,
                report_type="final",
                status=artifacts["report"]["status"],
                report=_sanitize_pg(artifacts["report"]),
                artifact_path="qa-report.json",
                sha256=artifacts["report_sha256"],
                created_at=_now(),
            )
        )
        report = artifacts["report"]
        job.models = _models_from_events(
            [*artifacts["translations"], *receipt.get("model_events", [])]
        )
        job.manifest = artifacts["manifest"]
        job.lease_expires_at = None
        status = report["status"]
        preview = (
            artifacts["manifest"].get("preview") is True
            or artifacts["manifest"].get("mode") in PREVIEW_MODES
        )
        if status == "blocked":
            job.state, job.stage, job.error = "failed", "qa", "qa_blocked"
            if request:
                request_state(session, request.source, "failed", error="qa_blocked")
            return
        if status == "manual_review":
            job.state, job.stage, job.error = "running", "qa", "manual_review_required"
            job.next_at = _now() + timedelta(hours=1)
            if request:
                request_state(
                    session,
                    request.source,
                    "queued",
                    error="manual_review_required",
                    next_at=job.next_at,
                )
            return
        if status != "passed":
            raise IRValidationError("Invalid QA status")
        if preview:
            job.state, job.stage, job.error = "translated", "qa", ""
            if request:
                request_state(session, request.source, "skipped", error="preview")
            return
        # Ordinary passed reports are machine-approved in the same transaction;
        # only manual_review requires the API's human approval record.
        job.state, job.stage, job.error = "translated", "publish", ""
        job.qa_report_sha256 = artifacts["report_sha256"]
        job.qa_approved_at = _now()
        if request:
            request_state(session, request.source, "queued", error="")

    def reconcile_receipts(self) -> int:
        with self.sessions() as session:
            jobs = list(
                session.execute(
                    select(Job).where(Job.state == "running").with_for_update()
                ).scalars()
            )
            for job in jobs:
                try:
                    with session.begin_nested():
                        self._reconcile_one(session, job)
                        session.flush()
                except (OSError, ValueError, TypeError, KeyError, IRValidationError) as error:
                    err_msg = _sanitize_pg(f"Corrupt translation artifacts: {error}")
                    job.state, job.stage = "failed", "qa"
                    job.error = err_msg
                    job.lease_expires_at = None
                    request = self._request(session, job)
                    if request:
                        request_state(session, request.source, "failed", error=err_msg)
                    record_publication(
                        session,
                        request.parent if request else None,
                        job.id,
                        None,
                        "receipt",
                        "failed",
                        {"error": _sanitize_pg(str(error))},
                    )
                except Exception as error:
                    print(
                        f"Coordinator _reconcile_one failed for job {job.id}: {error!r}",
                        file=sys.stderr, flush=True,
                    )
                    traceback.print_exc(file=sys.stderr)
                    err_msg = _sanitize_pg(f"Receipt reconciliation failed: {type(error).__name__}: {error}")[:500]
                    try:
                        with session.begin_nested():
                            job.state, job.stage = "failed", "qa"
                            job.error = err_msg
                            job.lease_expires_at = None
                            request = self._request(session, job)
                            if request:
                                request_state(session, request.source, "failed", error=err_msg)
                            session.flush()
                    except Exception:
                        traceback.print_exc(file=sys.stderr)
            session.commit()
            return len(jobs)

    def _publish_one(self, session: Session, request: Request) -> bool:
        from .publish.zotero import Conflict, publish_outputs
        from .publish.zotero import replace_redo_outputs as trash_previous

        job = session.get(Job, request.job_id, with_for_update=True)
        if job is None or job.state != "translated" or job.stage != "publish":
            return False
        root = self._root(job)
        final = session.execute(
            select(QAReport)
            .where(QAReport.job_id == job.id, QAReport.report_type == "final")
            .order_by(QAReport.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if (
            final is None
            or final.status not in {"passed", "manual_review"}
            or final.sha256 != job.qa_report_sha256
        ):
            return False
        report_path = resolve_artifact(root, "qa-report.json")
        if sha256_file(report_path) != final.sha256:
            raise Conflict("QA report hash mismatch")
        required = self._required_kinds(job)
        outputs = list(
            session.execute(
                select(Output).where(Output.job_id == job.id).with_for_update()
            ).scalars()
        )
        if set(required) - {row.kind for row in outputs}:
            raise Conflict("Required output is missing")
        verified = {row.kind for row in outputs if row.state == "verified"}
        remaining = [kind for kind in required if kind not in verified]
        try:
            if remaining:
                # Publisher commits each verified kind, so a transient failure
                # leaves durable progress which the next tick resumes.
                publish_outputs(
                    session,
                    self.remote,
                    root,
                    required_kinds=remaining,
                    record_event=record_publication,
                )
        except Conflict:
            raise
        except (OSError, RuntimeError, ValueError, httpx.HTTPError) as error:
            request = session.get(Request, request.source, with_for_update=True)
            attempts = request.remote_attempts + 1
            if attempts >= MAX_REMOTE_ATTEMPTS:
                request_state(
                    session,
                    request.source,
                    "failed",
                    error=f"{error}; remote retry budget exhausted",
                    remote_attempts=attempts,
                )
                job.state, job.stage = "failed", "publish"
                job.error = "remote_retry_budget_exhausted"
            else:
                request_state(
                    session,
                    request.source,
                    "publishing",
                    error=str(error),
                    remote_attempts=attempts,
                    next_at=_now()
                    + timedelta(seconds=retry_delay(self.settings.poll_seconds, attempts)),
                )
            session.commit()
            return False
        verified = {row.kind for row in outputs if row.state == "verified"}
        if set(required) != verified:
            session.commit()
            return False
        request = session.get(Request, request.source, with_for_update=True)
        job = session.get(Job, job.id, with_for_update=True)
        if set(required) == {"mono", "dual"}:
            by_kind = {row.kind: row for row in outputs}
            job.published_pair_sha256 = hashlib.sha256(
                canonical_json({kind: by_kind[kind].sha256 for kind in ("mono", "dual")}).encode()
            ).hexdigest()
        else:
            job.published_pair_sha256 = None
        request_state(session, request.source, "done", error="", remote_attempts=0)
        if request.replaces_job and set(required) == {"mono", "dual"}:
            trash_previous(session, self.remote, request.source, request.replaces_job)
        session.commit()
        if os.getenv("PAPER_RELEASE_VERIFIED_PDFS") == "1" and job.published_pair_sha256:
            from .publish.local_outputs import release_pair

            try:
                release_pair(root, job.published_pair_sha256, outputs)
            except (OSError, ValueError, RuntimeError):
                # A local cleanup error must not resubmit a committed publication.
                traceback.print_exc()
        return True

    def publish_ready(self, *, isolate_conflicts: bool = False) -> int:
        from .publish.zotero import Conflict

        if not self.publish_enabled:
            return 0
        with self.sessions() as session:
            requests = list(
                session.execute(
                    select(Request)
                    .join(Job, Job.id == Request.job_id)
                    .where(Request.state.in_(("publishing", "queued")),
                           Job.state == "translated", Job.stage == "publish")
                    .with_for_update(of=Request, skip_locked=True)
                ).scalars()
            )
            completed = 0
            for request in requests:
                if _aware(request.next_at) > _now():
                    continue
                if request.error == "manual_review_required":
                    continue
                try:
                    completed += int(self._publish_one(session, request))
                except Conflict as error:
                    if not isolate_conflicts:
                        raise
                    job = session.get(Job, request.job_id, with_for_update=True)
                    message = str(error)
                    if request.state == "done":
                        completed += 1
                    else:
                        job.state, job.error = "failed", message
                        request_state(session, request.source, "failed", error=message)
                    record_publication(session, request.parent, job.id, None,
                                       "publish", "failed", {"error": message})
            session.commit()
            return completed

    def scan_migrated_models(self, enabled: bool | None = None) -> int:
        """Mark legacy uncertainty; only explicit non-preferred evidence creates redo."""
        if enabled is None:
            enabled = bool(getattr(self.settings, "scan_migrated_models", False))
        if not enabled:
            return 0
        changed = 0
        with self.sessions() as session:
            requests = list(
                session.execute(
                    select(Request)
                    .where(
                        Request.state.in_(("done", "queued", "publishing")),
                        Request.redo_generation == 0,
                    )
                    .with_for_update()
                ).scalars()
            )
            for request in requests:
                if not request.job_id:
                    continue
                job = session.get(Job, request.job_id, with_for_update=True)
                if job is None or job.engine == "legacy":
                    continue
                if job.models:
                    preferred = self.settings.preferred_model_id
                    explicit_nonpreferred = any(
                        preferred is not None and model != preferred for model in job.models
                    )
                    if not explicit_nonpreferred:
                        continue
                    reason = "degraded_model"
                else:
                    reason = "model_unverified"
                request_state(
                    session,
                    request.source,
                    "redo",
                    error=reason,
                    retry_requested=False,
                    replaces_job=job.id,
                    redo_generation=1,
                    next_at=_now() + timedelta(seconds=redo_delay(1)),
                )
                changed += 1
            session.commit()
        return changed

    def tick(self, paused: bool = False, resource_available: bool | None = None,
             *, publish_inline: bool = True) -> None:
        self._reconcile_dispatch()
        self.reconcile_receipts()
        if publish_inline:
            self.publish_ready(isolate_conflicts=True)
        self.scheduler.tick(
            resource_available=(
                self.resource_available() if resource_available is None else resource_available
            ),
            paused=paused,
        )
        if self.admit_waiting is not None and not paused:
            self.admit_waiting()

    def run_forever(self, *, interval: float | None = None, cycles: int | None = None,
                    publish_inline: bool = True) -> None:
        delay = self.settings.poll_seconds if interval is None else interval
        if delay <= 0:
            raise ValueError("Coordinator interval must be positive")
        completed = 0
        self._stop.clear()
        while not self._stop.is_set() and (cycles is None or completed < cycles):
            try:
                self.tick(publish_inline=publish_inline)
            except Exception as error:
                print(f"Coordinator tick failed: {error!r}", file=sys.stderr, flush=True)
                traceback.print_exc(file=sys.stderr)
            completed += 1
            if cycles is None or completed < cycles:
                self._stop.wait(delay)

    def run_publisher(self) -> None:
        while not self._stop.is_set():
            try:
                self.publish_ready(isolate_conflicts=True)
            except Exception as error:
                print(f"Coordinator publisher failed: {error!r}", file=sys.stderr, flush=True)
                traceback.print_exc(file=sys.stderr)
            self._stop.wait(self.settings.poll_seconds)

    def stop(self) -> None:
        self._stop.set()


def create_coordinator(
    session_factory, settings, *, remote=None, publish: bool = True, units=None
) -> Coordinator:
    units = units or UnitStatus(Path(settings.dispatch_dir) / "unit-status.json")
    return Coordinator(session_factory, settings, units, remote=remote, publish=publish)
