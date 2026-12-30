"""Read-only V4 SQLite to V5 PostgreSQL migration with identity verification."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from paper_auto.identity import JOB_ID, output_key
from paper_auto.models import Job, Meta, Output, Request

META_TABLES = {"meta", "requests", "jobs", "outputs"}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _timestamp(value: Any, default: datetime | None = None) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc)
    if value in (None, "", 0, 0.0):
        return default or datetime.fromtimestamp(0, timezone.utc)
    return datetime.fromtimestamp(float(value), timezone.utc)


def _models(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        return value
    parsed = json.loads(value)
    if not isinstance(parsed, list) or any(not isinstance(item, str) for item in parsed):
        raise ValueError("Invalid V4 model evidence")
    return parsed


def _manifest(path: Path, job_id: str) -> dict[str, Any]:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("id") not in (None, job_id):
        raise ValueError("V4 manifest identity mismatch")
    return value


def read_snapshot(path: Path) -> dict[str, list[dict[str, Any]]]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = META_TABLES - tables
        if missing:
            raise ValueError(f"Missing V4 tables: {sorted(missing)}")
        return {table: [dict(row) for row in connection.execute(f"SELECT * FROM {table}")] for table in META_TABLES}
    finally:
        connection.close()


def verify_snapshot(snapshot: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    requests = snapshot["requests"]
    jobs = {job["id"]: job for job in snapshot["jobs"]}
    if len(jobs) != len(snapshot["jobs"]):
        raise ValueError("Duplicate V4 job identity")
    if len({row["source"] for row in requests}) != len(requests):
        raise ValueError("Duplicate V4 source identity")
    identities = []
    for output in snapshot["outputs"]:
        if not JOB_ID.fullmatch(output["job"]):
            raise ValueError("Invalid V4 job identity")
        expected = output_key(output["parent"], output["job"], output["kind"])
        if output["item_key"] != expected:
            raise ValueError("V4 output key mismatch")
        identities.append(
            {
                "parent": output["parent"], "job_id": output["job"], "kind": output["kind"],
                "item_key": output["item_key"],
                "marker": f"paper-auto:{output['parent']}:{output['job']}:{output['kind']}",
            }
        )
    return {
        "counts": {table: len(rows) for table, rows in snapshot.items()},
        "output_identities": identities,
        "request_job_references_valid": all(
            row["job"] is None or row["job"] in jobs for row in requests
        ),
    }


def migrate(
    sqlite_path: Path,
    database_url: str,
    state_dir: Path | None = None,
    dry_run: bool = False,
    commit: bool = True,
    legacy_state_dir: Path | None = None,
) -> dict[str, Any]:
    snapshot = read_snapshot(sqlite_path)
    verification = verify_snapshot(snapshot)
    source_sha = sha256_file(sqlite_path)
    legacy_root = Path(legacy_state_dir or state_dir or Path.cwd()).resolve()
    if dry_run:
        return {"dry_run": True, "source_sha256": source_sha, **verification}
    engine = create_engine(database_url)
    with Session(engine) as session:
        existing = session.scalar(select(func.count()).select_from(Request))
        if existing:
            raise ValueError("Target requests table is not empty")
        meta = {row["key"]: json.loads(row["value"]) for row in snapshot["meta"]}
        meta["v4_source_sha256"] = source_sha
        epochs = {"requests": {}, "jobs": {}}
        for old in snapshot["requests"]:
            epochs["requests"][old["source"]] = {"next_at": old.get("next_at"), "updated": old.get("updated")}
        for old in snapshot["jobs"]:
            epochs["jobs"][old["id"]] = {"created": old.get("created"), "next_at": old.get("next_at")}
        meta["v4_epochs"] = epochs
        for key, value in meta.items():
            session.merge(Meta(key=key, value=value))
        session.flush()
        manifests: dict[str, dict[str, Any]] = {}
        for old in snapshot["jobs"]:
            job_id = old["id"]
            if legacy_state_dir is not None or state_dir is not None:
                manifest_path = legacy_root / "jobs" / job_id / "job.json"
                manifest = _manifest(manifest_path, job_id)
            else:
                manifest = {}
            manifests[job_id] = manifest
            if old["state"] == "running":
                raise ValueError("V4 snapshot contains a running job")
            session.add(
                Job(
                    id=job_id,
                    state=old["state"],
                    stage="publish" if old["state"] == "translated" else "intake",
                    attempts=old.get("attempts") or 0,
                    error=old.get("error") or "",
                    models=_models(old.get("models")),
                    created_at=_timestamp(old.get("created"), datetime.now(timezone.utc)),
                    next_at=_timestamp(old.get("next_at"), datetime.now(timezone.utc)),
                    source_sha256=manifest.get("source_sha256", ""),
                    profile_hash=manifest.get("profile", ""),
                    engine="legacy",
                    run_dir=str(legacy_root / "jobs" / job_id),
                    manifest={
                        "artifact_root": "jobs",
                        "v4_job_id": job_id,
                        "v4_run_dir": str(legacy_root / "jobs" / job_id),
                        **manifest,
                    },
                )
            )
        session.flush()
        for old in snapshot["requests"]:
            session.add(
                Request(
                    source=old["source"], parent=old.get("parent"), title=old.get("title") or "",
                    state=old["state"], job_id=old.get("job"), source_md5=old.get("source_md5"),
                    next_at=_timestamp(old.get("next_at"), datetime.now(timezone.utc)),
                    error=old.get("error") or "", retry_requested=bool(old.get("retry_requested")),
                    redo_generation=old.get("redo_generation") or 0,
                    replaces_job=old.get("replaces_job") or "",
                    remote_attempts=old.get("remote_attempts") or 0,
                    created_at=_timestamp(old.get("updated"), datetime.now(timezone.utc)),
                    updated_at=_timestamp(old.get("updated"), datetime.now(timezone.utc)),
                )
            )
        session.flush()
        for old in snapshot["outputs"]:
            session.add(
                Output(
                    parent=old["parent"], job_id=old["job"], kind=old["kind"],
                    item_key=old["item_key"], state=old["state"], sha256=old.get("sha256"),
                    bytes=old.get("bytes"), pages=old.get("pages"), mtime_ms=old.get("mtime_ms"),
                    published_at=_timestamp(old.get("published_at"), None) if old.get("published_at") else None,
                )
            )
        if not commit:
            session.rollback()
            return {"dry_run": True, "source_sha256": source_sha, **verification}
        session.commit()
        counts = {
            "requests": session.scalar(select(func.count()).select_from(Request)),
            "jobs": session.scalar(select(func.count()).select_from(Job)),
            "outputs": session.scalar(select(func.count()).select_from(Output)),
        }
        expected_counts = {key: verification["counts"][key] for key in ("requests", "jobs", "outputs")}
        if counts != expected_counts:
            raise ValueError(f"Migrated count mismatch: {counts} != {expected_counts}")
        if session.bind.dialect.name == "postgresql":
            session.execute(text("SELECT pg_advisory_lock(hashtext('paper-auto-v5-migration'))"))
            session.execute(text("SELECT pg_advisory_unlock(hashtext('paper-auto-v5-migration'))"))
    engine.dispose()
    source_counts = verification["counts"]
    return {
        "source_sha256": source_sha,
        "counts": counts,
        "source_counts": source_counts,
        "output_identities": verification["output_identities"],
        "request_job_references_valid": verification["request_job_references_valid"],
    }

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sqlite", type=Path, required=True)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--legacy-state-dir", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    result = migrate(args.sqlite, args.database_url, args.state_dir, args.dry_run, legacy_state_dir=args.legacy_state_dir)
    # Never include paper titles or paths in migration evidence.
    print(json.dumps({"source_sha256": result["source_sha256"], "counts": result["counts"], "dry_run": result.get("dry_run", False)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
