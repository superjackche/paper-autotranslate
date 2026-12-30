"""Scheduler with one refill per tick, PostgreSQL locking, and receipt recovery."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import DispatchOutbox, Job
from .queue import (
    _aware,
    claim_next,
    get_meta,
    read_receipt,
    recover_expired,
    retry_delay,
    set_meta,
)


class Units(Protocol):
    def active(self, job_id: str, target: str = "paper-job") -> bool: ...


class Scheduler:
    def __init__(
        self,
        session_factory,
        units: Units,
        state_dir: Path,
        max_interrupted_attempts: int = 3,
        poll_seconds: int = 5,
        lease_seconds: int = 180,
        max_parallel: int = 3,
    ):
        self.sessions = session_factory
        self.units = units
        self.state_dir = Path(state_dir)
        self.max_interrupted_attempts = max_interrupted_attempts
        self.poll_seconds = poll_seconds
        self.lease_seconds = lease_seconds
        self.max_parallel = max(1, int(max_parallel))

    def root(self, job: Job) -> Path:
        return Path(job.run_dir)

    def enqueue_dispatch(self, session: Session, job: Job, command: str = "start") -> DispatchOutbox:
        existing = session.execute(
            select(DispatchOutbox).where(DispatchOutbox.job_id == job.id).with_for_update()
        ).scalar_one_or_none()
        if existing is not None:
            existing.command = command
            existing.target = "paper-compat" if job.engine == "babeldoc" else "paper-job"
            existing.state = "restart_requested" if command == "restart" else "pending"
            existing.dispatched_at = None
            return existing
        outbox = DispatchOutbox(
            job_id=job.id,
            target="paper-compat" if job.engine == "babeldoc" else "paper-job",
            command=command,
            state="restart_requested" if command == "restart" else "pending",
        )
        session.add(outbox)
        session.flush()
        return outbox

    def reconcile_active(self, session: Session) -> int:
        running = list(session.execute(select(Job).where(
            Job.state == "running", Job.error != "manual_review_required"
        ).with_for_update()).scalars())
        active = 0
        for job in running:
            target = "paper-compat" if job.engine == "babeldoc" else "paper-job"
            if self.units.active(job.id, target):
                active += 1
                continue
            receipt_path = self.root(job) / "receipts" / f"result-{job.attempts}.json"
            try:
                receipt = read_receipt(self.root(job), job.id, job.attempts)
            except ValueError:
                receipt = None
            if receipt_path.exists() and receipt is None:
                job.state = "failed"
                job.error = "Corrupt translation attempt receipt"
                job.lease_expires_at = None
                continue
            if receipt is not None and receipt["status"] != "running":
                if receipt["status"] == "succeeded":
                    allowed = {"mono", "dual"} if "dual" in receipt["outputs"] else {"mono"}
                    if set(receipt["outputs"]) != allowed:
                        job.state = "failed"
                        job.error = "Invalid translation attempt receipt"
                        continue
                    job.state = "translated"
                    job.stage = "qa"
                    job.error = ""
                else:
                    job.state = "failed"
                    job.stage = receipt["stage"]
                    job.error = receipt["error"] or "Translation attempt failed"
                job.models = sorted(
                    {m for event in receipt["model_events"] for m in (event.get("actual_model") if isinstance(event.get("actual_model"), list) else [event.get("actual_model")]) if isinstance(m, str) and m}
                )
                job.lease_expires_at = None
                continue
            if job.heartbeat_at is not None:
                if datetime.now(timezone.utc) - _aware(job.heartbeat_at) < timedelta(
                    seconds=self.lease_seconds
                ):
                    continue
            used = max(1, job.attempts - job.retry_base_attempt)
            if used >= self.max_interrupted_attempts:
                job.state = "failed"
                job.error = "Translation process interrupted; attempt budget exhausted"
            else:
                job.state = "ready"
                job.error = "Translation process interrupted"
                job.next_at = datetime.now(timezone.utc) + timedelta(
                    seconds=retry_delay(self.poll_seconds, used)
                )
            job.lease_expires_at = None
        return active

    def _stop_and_wait(self, job: Job) -> None:
        stop = getattr(self.units, "stop_and_wait", None)
        if stop is None:
            raise RuntimeError("Unit adapter cannot stop and wait")
        stop(job.id, "paper-compat" if job.engine == "babeldoc" else "paper-job")

    def tick(self, resource_available: bool = True, paused: bool = False) -> Job | None:
        with self.sessions() as session:
            try:
                active = self.reconcile_active(session)
                active = min(active, session.scalar(select(func.count()).select_from(Job).where(Job.state == "running")))
                recover_expired(
                    session,
                    self.lease_seconds,
                    self.max_interrupted_attempts,
                    heartbeat_timeout_seconds=120,
                    unit_state=lambda job: "active" if self.units.active(
                        job.id, "paper-compat" if job.engine == "babeldoc" else "paper-job"
                    ) else "inactive",
                    stop_and_wait=self._stop_and_wait,
                )
                active = min(active, session.scalar(select(func.count()).select_from(Job).where(Job.state == "running")))
                paused = paused or bool(get_meta(session, "paused", False))
                if paused or not resource_available or active >= self.max_parallel:
                    session.commit()
                    return None
                job = claim_next(session, self.lease_seconds, max_parallel=self.max_parallel)
                if job is None:
                    set_meta(session, "queue_wait", "no_due_job")
                    session.commit()
                    return None
                session.flush()
                self.enqueue_dispatch(session, job)
                set_meta(session, "queue_wait", "")
                session.commit()
                return job
            except Exception:
                session.rollback()
                raise

    def reconstruct_spool(self, dispatch_dir: Path) -> list[dict[str, Any]]:
        """Return spool requests; host reconciliation executes the systemctl commands."""
        from .dispatch import validate_dispatch

        requests = []
        with self.sessions() as session:
            rows = session.execute(
                select(DispatchOutbox, Job)
                .join(Job, Job.id == DispatchOutbox.job_id)
                .where(DispatchOutbox.state.in_(("pending", "dispatching", "restart_requested")))
            )
            for row, job in rows:
                if row.command in {"start", "restart"} and job.state != "running":
                    continue
                value = {"job_id": row.job_id, "target": row.target, "command": row.command}
                if job.attempts:
                    value["attempt"] = job.attempts
                requests.append(validate_dispatch(value))
        return requests

    def complete_dispatch(self, job_id: str, expected: dict | None = None) -> None:
        with self.sessions() as session:
            row = session.execute(
                select(DispatchOutbox).where(DispatchOutbox.job_id == job_id).with_for_update()
            ).scalar_one()
            if expected is not None:
                job = session.get(Job, job_id)
                if (row.command != expected["command"] or row.target != expected["target"]
                        or (job.attempts or None) != expected.get("attempt")):
                    return
            row.state = "dispatched"
            row.dispatched_at = datetime.now(timezone.utc)
            session.commit()
