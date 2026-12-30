"""Candidate-only V4 SQLite export; publication events are folded into the ledger."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from paper_auto.models import Job, Meta, Output, PublicationEvent, Request

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE requests(
 source TEXT PRIMARY KEY, parent TEXT, title TEXT DEFAULT '', state TEXT NOT NULL DEFAULT 'waiting',
 job TEXT, source_md5 TEXT, next_at REAL DEFAULT 0, error TEXT DEFAULT '',
 retry_requested INTEGER DEFAULT 0, redo_generation INTEGER DEFAULT 0,
 replaces_job TEXT DEFAULT '', remote_attempts INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL
);
CREATE TABLE jobs(
 id TEXT PRIMARY KEY, state TEXT NOT NULL, attempts INTEGER DEFAULT 0, error TEXT DEFAULT '',
 models TEXT DEFAULT '', created REAL NOT NULL, next_at REAL NOT NULL DEFAULT 0,
 retry_base_attempt INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE outputs(
 parent TEXT NOT NULL, job TEXT NOT NULL, kind TEXT NOT NULL,
 item_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL DEFAULT 'planned',
 sha256 TEXT, bytes INTEGER, pages INTEGER, mtime_ms INTEGER, published_at REAL,
 PRIMARY KEY(parent,job,kind)
);
"""


def _epoch(value: Any) -> float:
    return value.timestamp() if value is not None else 0.0


def export_v4(database_url: str, output: Path, commit: bool = True) -> dict[str, Any]:
    output = Path(output)
    if output.exists():
        raise FileExistsError("Refusing to overwrite an existing candidate")
    engine = create_engine(database_url)
    with Session(engine) as session:
        requests = list(session.execute(select(Request)).scalars())
        jobs = list(session.execute(select(Job)).scalars())
        outputs = list(session.execute(select(Output)).scalars())
        meta = {row.key: row.value for row in session.execute(select(Meta)).scalars()}
        epochs = meta.get("v4_epochs") or {}

        def legacy_epoch(table, key, field, fallback):
            value = epochs.get(table, {}).get(key, {}).get(field)
            return value if value is not None else fallback

        events = list(session.execute(select(PublicationEvent).order_by(PublicationEvent.id)).scalars())
        if any(job.state == "running" for job in jobs):
            raise ValueError("V5 has running jobs; pause and drain before export")
        output.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{output.name}.", dir=output.parent)
        os.close(fd)
        try:
            connection = sqlite3.connect(temporary)
            try:
                connection.executescript(SCHEMA)
                connection.executemany("INSERT INTO meta VALUES(?,?)", ((key, json.dumps(value)) for key, value in meta.items()))
                connection.executemany(
                    "INSERT INTO jobs(id,state,attempts,error,models,created,next_at,retry_base_attempt) VALUES(?,?,?,?,?,?,?,?)",
                    ((job.id, job.state, job.attempts, job.error,
                      json.dumps(job.models) if job.models or job.engine != "legacy" else "",
                      legacy_epoch("jobs", job.id, "created", _epoch(job.created_at))
                      if job.engine == "legacy" else _epoch(job.created_at),
                      legacy_epoch("jobs", job.id, "next_at", _epoch(job.next_at))
                      if job.engine == "legacy" else _epoch(job.next_at), job.retry_base_attempt) for job in jobs),
                )
                connection.executemany(
                    "INSERT INTO requests(source,parent,title,state,job,source_md5,next_at,error,retry_requested,redo_generation,replaces_job,remote_attempts,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((row.source, row.parent, row.title, row.state, row.job_id, row.source_md5,
                      legacy_epoch("requests", row.source, "next_at", _epoch(row.next_at)),
                      row.error, int(row.retry_requested), row.redo_generation, row.replaces_job,
                      row.remote_attempts,
                      legacy_epoch("requests", row.source, "updated", _epoch(row.updated_at))) for row in requests),
                )
                connection.executemany(
                    "INSERT INTO outputs(parent,job,kind,item_key,state,sha256,bytes,pages,mtime_ms,published_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ((row.parent, row.job_id, row.kind, row.item_key, row.state, row.sha256,
                      row.bytes, row.pages, row.mtime_ms, _epoch(row.published_at) if row.published_at else None)
                     for row in outputs),
                )
                # V4 has no event table. Preserve evidence in meta and keep its
                # publication effects represented by the output states above.
                connection.execute(
                    "INSERT INTO meta VALUES(?,?)",
                    ("v5_publication_events", json.dumps([
                        {
                            "id": event.id, "parent": event.parent, "job_id": event.job_id,
                            "kind": event.kind, "stage": event.stage, "status": event.status,
                            "detail": event.detail, "created_at": event.created_at.isoformat(),
                        }
                        for event in events
                    ])),
                )
                connection.commit()
                connection.execute("PRAGMA wal_checkpoint(FULL)")
                connection.execute("VACUUM")
            finally:
                connection.close()
            with open(temporary, "rb") as stream:
                os.fsync(stream.fileno())
            if not commit:
                Path(temporary).unlink(missing_ok=True)
                return {"counts": {"requests": len(requests), "jobs": len(jobs), "outputs": len(outputs)}, "committed": False}
            os.replace(temporary, output)
        finally:
            Path(temporary).unlink(missing_ok=True)
    engine.dispose()
    return {
        "path": str(output),
        "counts": {"requests": len(requests), "jobs": len(jobs), "outputs": len(outputs)},
        "publication_events": len(events),
        "committed": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    result = export_v4(args.database_url, args.output, commit=not args.dry_run)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
