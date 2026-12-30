"""Durable jobs, provider submission intents, and a transactional callback outbox."""

import json
import os
import sqlite3
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import uuid4

from .documents import PartFile, sync_directory
from .models import JobStatus, Problem, Upload

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, identity TEXT NOT NULL,
    status TEXT NOT NULL, upload TEXT NOT NULL, options TEXT NOT NULL,
    model TEXT NOT NULL, source_file TEXT NOT NULL, created_at REAL NOT NULL,
    source_pages INTEGER, pages_total INTEGER, pages_done INTEGER NOT NULL DEFAULT 0,
    error TEXT, UNIQUE(owner, identity)
);
CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs(status, created_at);
CREATE TABLE IF NOT EXISTS submission_keys (
    owner TEXT NOT NULL, key TEXT NOT NULL, job_id TEXT NOT NULL REFERENCES jobs(id),
    PRIMARY KEY(owner, key)
);
CREATE TABLE IF NOT EXISTS parts (
    job_id TEXT NOT NULL REFERENCES jobs(id), number INTEGER NOT NULL,
    input_file TEXT NOT NULL, input_sha256 TEXT NOT NULL, source_pages TEXT NOT NULL,
    batch_id TEXT NOT NULL UNIQUE, status TEXT NOT NULL, next_at REAL NOT NULL DEFAULT 0,
    provider_id TEXT UNIQUE, provider_model_evidence TEXT, started_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0, error TEXT,
    PRIMARY KEY(job_id, number)
);
CREATE INDEX IF NOT EXISTS parts_status_due ON parts(status, next_at);
CREATE TABLE IF NOT EXISTS outbox (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id), status TEXT NOT NULL, attempts INTEGER NOT NULL,
    next_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS scheduler (id INTEGER PRIMARY KEY CHECK (id = 1), next_submit REAL);
INSERT OR IGNORE INTO scheduler VALUES (1, 0);
PRAGMA user_version=1;
"""


class Store:
    def __init__(self, root: Path, max_pending: int) -> None:
        self.root = root
        self.max_pending = max_pending
        self.db = sqlite3.connect(root / "jobs.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        if self.db.execute("PRAGMA user_version").fetchone()[0] not in {0, 1}:
            self.db.close()
            raise RuntimeError("Unsupported OCR database schema")
        self.db.executescript(SCHEMA)
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(parts)")}
        if "provider_model_evidence" not in columns:
            self.db.execute("ALTER TABLE parts ADD COLUMN provider_model_evidence TEXT")
            self.db.commit()

    def job_path(self, job_id: str) -> Path:
        return self.root / "jobs" / job_id

    def enqueue(
        self,
        owner: str,
        key: str | None,
        upload: Upload,
        options: dict[str, bool],
        model: str,
        filename: str,
        file: Path,
    ) -> JobStatus:
        metadata = json.dumps(asdict(upload), sort_keys=True)
        parameters = json.dumps(options, sort_keys=True)
        identity = sha256(f"v2\n{model}\n{metadata}\n{parameters}".encode()).hexdigest()
        with self.db:
            if key:
                row = self.db.execute(
                    """SELECT j.id, j.identity FROM submission_keys k JOIN jobs j ON j.id=k.job_id
                       WHERE k.owner=? AND k.key=?""",
                    (owner, key),
                ).fetchone()
                if row and row["identity"] != identity:
                    raise Problem(
                        "idempotency_conflict", "This key is already bound to another job", 409
                    )
            row = self.db.execute(
                "SELECT id FROM jobs WHERE owner=? AND identity=?",
                (owner, identity),
            ).fetchone()
            if row is None:
                pending = self.db.execute(
                    "SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')"
                ).fetchone()[0]
                if pending >= self.max_pending:
                    raise Problem("queue_full", "OCR queue is full, retry later", 429)
                job_id = uuid4().hex
                directory = self.job_path(job_id)
                directory.mkdir(mode=0o700)
                os.replace(file, directory / filename)
                sync_directory(directory)
                sync_directory(directory.parent)
                self.db.execute(
                    """INSERT INTO jobs(id, owner, identity, status, upload, options, model,
                       source_file, created_at) VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?)""",
                    (job_id, owner, identity, metadata, parameters, model, filename, time()),
                )
            else:
                job_id = row["id"]
            if key:
                self.db.execute(
                    "INSERT OR IGNORE INTO submission_keys VALUES (?, ?, ?)", (owner, key, job_id)
                )
        return self.status(self.get_job(job_id, owner))

    def get_job(self, job_id: str, owner: str) -> sqlite3.Row:
        job = self.db.execute(
            """SELECT j.*, o.status AS callback_status FROM jobs j LEFT JOIN outbox o
               ON j.id=o.job_id WHERE j.id=? AND j.owner=?""",
            (job_id, owner),
        ).fetchone()
        if not job:
            raise Problem("job_not_found", "OCR job not found", 404)
        return job

    def _job_evidence(self, row: sqlite3.Row) -> dict[str, object] | None:
        evidence = {}
        for part in self.db.execute(
            "SELECT provider_model_evidence FROM parts WHERE job_id=?", (row["id"],)
        ):
            for key, value in json.loads(part["provider_model_evidence"] or "{}").items():
                if key in evidence and evidence[key] != value:
                    return None
                evidence[key] = value
        return evidence or None

    def status(self, row: sqlite3.Row) -> JobStatus:
        request = json.loads(row["upload"])
        return JobStatus(
            job_id=row["id"],
            status=row["status"],
            mode=request["mode"],
            model=row["model"],
            provider_model_evidence=self._job_evidence(row),
            source={
                "sha256": request["sha256"],
                "media_type": request["media_type"],
                "size_bytes": request["size_bytes"],
                "page_count": row["source_pages"],
            },
            pages_total=row["pages_total"],
            pages_done=row["pages_done"],
            result_path=f"/v1/jobs/{row['id']}/result" if row["status"] == "succeeded" else None,
            error=json.loads(row["error"]) if row["error"] else None,
            callback_status=row["callback_status"],
        )

    def next_to_prepare(self, limit: int) -> sqlite3.Row | None:
        return self.db.execute(
            """SELECT * FROM jobs WHERE status='queued' AND
               (SELECT COUNT(*) FROM jobs WHERE status='running') < ?
               ORDER BY created_at LIMIT 1""",
            (limit,),
        ).fetchone()

    def prepared(self, job_id: str, total: int, files: list[PartFile]) -> None:
        with self.db:
            self.db.executemany(
                """INSERT INTO parts(job_id, number, input_file, input_sha256, source_pages,
                   batch_id, status) VALUES (?, ?, ?, ?, ?, ?, 'queued')""",
                [
                    (
                        job_id,
                        i,
                        part.path.name,
                        part.sha256,
                        json.dumps(part.source_pages),
                        f"og-{job_id}-{i}",
                    )
                    for i, part in enumerate(files, start=1)
                ],
            )
            self.db.execute(
                "UPDATE jobs SET status='running', source_pages=?, pages_total=? WHERE id=?",
                (total, sum(len(part.source_pages) for part in files), job_id),
            )

    def ready_parts(self, limit: int) -> list[sqlite3.Row]:
        now = time()
        selection = "SELECT p.*, j.upload, j.options, j.model FROM parts p JOIN jobs j ON j.id=p.job_id "
        active = self.db.execute(
            selection + "WHERE p.status IN ('submitting', 'accepted') AND p.next_at<=? "
            "ORDER BY p.next_at LIMIT ?",
            (now, limit),
        ).fetchall()
        open_count = self.db.execute(
            "SELECT COUNT(*) FROM parts WHERE status IN ('submitting','accepted')"
        ).fetchone()[0]
        pause_until = self.db.execute("SELECT next_submit FROM scheduler WHERE id=1").fetchone()[0]
        capacity = max(0, limit - open_count)
        if not capacity or pause_until > now:
            return active
        queued = self.db.execute(
            selection + "WHERE p.status='queued' AND j.status='running' AND p.next_at<=? "
            "ORDER BY p.number, j.created_at LIMIT ?",
            (now, capacity),
        ).fetchall()
        return active + queued

    def begin_submission(self, row: sqlite3.Row) -> None:
        with self.db:
            self.db.execute(
                """UPDATE parts SET status='submitting', started_at=?, attempts=attempts+1
                   WHERE job_id=? AND number=? AND status='queued'""",
                (time(), row["job_id"], row["number"]),
            )

    def defer_part(self, row: sqlite3.Row, delay: float) -> None:
        with self.db:
            self.db.execute(
                "UPDATE parts SET next_at=? WHERE job_id=? AND number=?",
                (time() + delay, row["job_id"], row["number"]),
            )

    def queue_full(
        self, row: sqlite3.Row, delay: float, *, final_error: dict[str, str] | None = None
    ) -> None:
        deadline = time() + delay
        with self.db:
            self.db.execute(
                "UPDATE scheduler SET next_submit=MAX(next_submit, ?) WHERE id=1", (deadline,)
            )
            if final_error is not None:
                self._fail_part(row, final_error)
                return
            self.db.execute(
                """UPDATE parts SET status=CASE WHEN EXISTS (SELECT 1 FROM parts sibling
                   WHERE sibling.job_id=parts.job_id AND sibling.status='failed') THEN 'cancelled'
                   ELSE 'queued' END, started_at=NULL, next_at=? WHERE job_id=? AND number=?""",
                (deadline, row["job_id"], row["number"]),
            )

    def accepted_part(
        self, row: sqlite3.Row, provider_id: str, delay: float,
        evidence: dict[str, object] | None = None,
    ) -> None:
        with self.db:
            encoded = json.dumps(evidence or {}, sort_keys=True)
            self.db.execute(
                """UPDATE parts SET status='accepted', provider_id=?, next_at=?,
                   provider_model_evidence=CASE WHEN ? != '{}' THEN ? ELSE provider_model_evidence END
                   WHERE job_id=? AND number=?""",
                (provider_id, time() + delay, encoded, encoded, row["job_id"], row["number"]),
            )

    def completed_part(self, row: sqlite3.Row, pages: int) -> None:
        with self.db:
            self.db.execute(
                "UPDATE parts SET status='succeeded' WHERE job_id=? AND number=?",
                (row["job_id"], row["number"]),
            )
            self.db.execute(
                "UPDATE jobs SET pages_done=pages_done+? WHERE id=?", (pages, row["job_id"])
            )

    def failed_part(self, row: sqlite3.Row, error: dict[str, str]) -> None:
        with self.db:
            self._fail_part(row, error)

    def _fail_part(self, row: sqlite3.Row, error: dict[str, str]) -> None:
        """Fail the part and cancel its queued siblings in the caller's transaction."""
        self.db.execute(
            "UPDATE parts SET status='failed', error=? WHERE job_id=? AND number=?",
            (json.dumps(error), row["job_id"], row["number"]),
        )
        self.db.execute(
            "UPDATE parts SET status='cancelled' WHERE job_id=? AND status='queued'",
            (row["job_id"],),
        )

    def ready_to_finish(self) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT * FROM jobs j WHERE j.status='running' AND NOT EXISTS (SELECT 1 FROM parts p
               WHERE p.job_id=j.id AND p.status IN ('queued', 'submitting', 'accepted'))"""
        ).fetchall()

    def parts(self, job_id: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM parts WHERE job_id=? ORDER BY number", (job_id,)
        ).fetchall()

    def terminal(self, job: sqlite3.Row, error: dict[str, str] | None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE jobs SET status=?, error=? WHERE id=?",
                (
                    "failed" if error else "succeeded",
                    json.dumps(error) if error else None,
                    job["id"],
                ),
            )
            if json.loads(job["upload"])["notify"]:
                self.db.execute(
                    "INSERT INTO outbox VALUES (?, 'pending', 0, ?)", (job["id"], time())
                )

    def next_callback(self) -> sqlite3.Row | None:
        return self.db.execute(
            """SELECT j.*, o.status AS callback_status, o.attempts FROM outbox o JOIN jobs j
               ON j.id=o.job_id WHERE o.status='pending' AND o.next_at<=? ORDER BY o.next_at LIMIT 1""",
            (time(),),
        ).fetchone()

    def callback_attempt(self, job_id: str, status: str, delay: float = 0) -> None:
        with self.db:
            self.db.execute(
                "UPDATE outbox SET status=?, attempts=attempts+1, next_at=? WHERE job_id=?",
                (status, time() + delay, job_id),
            )
