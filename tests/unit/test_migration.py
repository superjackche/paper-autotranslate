import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from paper_auto.identity import marker, output_key
from paper_auto.models import Base, Job, Output, Request
from tools.export_v5_to_v4 import export_v4
from tools.migrate_v4_to_v5 import migrate, read_snapshot, verify_snapshot


def make_snapshot(path: Path):
    connection = sqlite3.connect(path)
    connection.executescript("""
    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE requests(source TEXT PRIMARY KEY,parent TEXT,title TEXT DEFAULT '',state TEXT NOT NULL,
      job TEXT,source_md5 TEXT,next_at REAL DEFAULT 0,error TEXT DEFAULT '',retry_requested INTEGER DEFAULT 0,
      redo_generation INTEGER DEFAULT 0,replaces_job TEXT DEFAULT '',remote_attempts INTEGER DEFAULT 0,updated REAL NOT NULL);
    CREATE TABLE jobs(id TEXT PRIMARY KEY,state TEXT NOT NULL,attempts INTEGER DEFAULT 0,error TEXT DEFAULT '',
      models TEXT DEFAULT '',created REAL NOT NULL,next_at REAL NOT NULL DEFAULT 0,retry_base_attempt INTEGER DEFAULT 0);
    CREATE TABLE outputs(parent TEXT NOT NULL,job TEXT NOT NULL,kind TEXT NOT NULL,item_key TEXT NOT NULL UNIQUE,
      state TEXT NOT NULL DEFAULT 'planned',PRIMARY KEY(parent,job,kind));
    """)
    job = hashlib.sha256(b"legacy").hexdigest()
    connection.execute("INSERT INTO meta VALUES('paused',?)", (json.dumps(False),))
    connection.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)", (job, "translated", 2, "", "[]", 1.0, 0.0, 0))
    connection.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("ABCDEFGH", "PARENT00", "Private title", "done", job, "md5", 0.0, "", 0, 0, "", 0, 2.0))
    for kind in ("mono", "dual"):
        connection.execute("INSERT INTO outputs VALUES(?,?,?,?,?)",
                           ("PARENT00", job, kind, output_key("PARENT00", job, kind), "verified"))
    connection.commit()
    connection.close()
    return job


def test_snapshot_verification_and_roundtrip(tmp_path):
    sqlite = tmp_path / "v4.sqlite"
    job = make_snapshot(sqlite)
    snapshot = read_snapshot(sqlite)
    result = verify_snapshot(snapshot)
    assert result["counts"] == {"requests": 1, "jobs": 1, "outputs": 2, "meta": 1}
    assert result["output_identities"][0]["marker"] == marker("PARENT00", job, "mono")

    target = tmp_path / "v5.sqlite"
    engine = create_engine(f"sqlite:///{target}")
    Base.metadata.create_all(engine)
    url = f"sqlite:///{target}"
    result = migrate(sqlite, url, state_dir=tmp_path / "state")
    assert result["counts"] == {"requests": 1, "jobs": 1, "outputs": 2}
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        migrated = session.get(Job, job)
        assert migrated.run_dir == str(tmp_path / "state" / "jobs" / job)
        assert migrated.manifest["artifact_root"] == "jobs"
        assert migrated.state == "translated"
        assert session.get(Request, "ABCDEFGH").parent == "PARENT00"
        output = session.execute(select(Output).where(Output.kind == "mono")).scalar_one()
        output.sha256 = "a" * 64
        output.bytes = 123
        output.pages = 4
        output.mtime_ms = 456
        session.commit()
    candidate = tmp_path / "candidate.sqlite"
    exported = export_v4(url, candidate)
    assert exported["counts"] == {"requests": 1, "jobs": 1, "outputs": 2}
    connection = sqlite3.connect(candidate)
    assert connection.execute("SELECT count(*) FROM requests").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM outputs").fetchone()[0] == 2
    assert connection.execute("SELECT item_key FROM outputs WHERE kind='mono'").fetchone()[0] == output_key("PARENT00", job, "mono")
    assert connection.execute("SELECT sha256,bytes,pages,mtime_ms FROM outputs WHERE kind='mono'").fetchone() == ("a" * 64, 123, 4, 456)
    connection.close()


def test_migration_refuses_nonempty_target(tmp_path):
    sqlite = tmp_path / "v4.sqlite"
    make_snapshot(sqlite)
    target = tmp_path / "v5.sqlite"
    engine = create_engine(f"sqlite:///{target}")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(Request.__table__.insert().values(source="ABCDEFGH", state="waiting"))
    with pytest.raises(ValueError, match="not empty"):
        migrate(sqlite, f"sqlite:///{target}")


def test_export_refuses_running_and_existing(tmp_path):
    target = tmp_path / "v5.sqlite"
    engine = create_engine(f"sqlite:///{target}")
    Base.metadata.create_all(engine)
    job = hashlib.sha256(b"x").hexdigest()
    with engine.begin() as connection:
        connection.execute(Job.__table__.insert().values(id=job, state="running", run_dir="jobs/x"))
    with pytest.raises(ValueError, match="running"):
        export_v4(f"sqlite:///{target}", tmp_path / "candidate.sqlite")
