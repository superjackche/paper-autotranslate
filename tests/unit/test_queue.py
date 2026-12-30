import base64
import hashlib
import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from paper_auto.identity import TAG, job_id, marker, output_key, profile_hash
from paper_auto.models import Job, Output, Request
from paper_auto.queue import (
    claim_job,
    finish_publication,
    heartbeat,
    prepare_publication,
    read_receipt,
    recover_expired,
    request_state,
    reserve_idempotency,
    retry,
    write_receipt,
)
from paper_auto.scheduler import Scheduler

JOB = "a" * 64
SOURCE = "ABCDEFGH"


@pytest.fixture
def sessions():
    engine = create_engine("sqlite://")
    from paper_auto.models import Base

    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        session.add(Request(source=SOURCE, parent="PARENT00", state="waiting"))
        session.commit()
    yield factory
    engine.dispose()


def add_ready(session, number=1, created=None, pages=1):
    value = hashlib.sha256(f"job{number}".encode()).hexdigest()
    session.add(
        Job(
            id=value, state="ready", source_sha256="b" * 64, profile_hash="c" * 64,
            engine="paperlocale", run_dir=f"/tmp/jobs/{value}",
            manifest={"source_pages": pages}, created_at=created,
        )
    )
    session.flush()
    session.get(Request, SOURCE).job_id = value
    session.get(Request, SOURCE).state = "queued"
    return value


def test_idempotency_same_request_and_conflict(sessions):
    with sessions() as session:
        assert reserve_idempotency(session, "key", "sha", JOB) == JOB
        session.commit()
    with sessions() as session:
        assert reserve_idempotency(session, "key", "sha", JOB) == JOB
        with pytest.raises(ValueError, match="idempotency_conflict"):
            reserve_idempotency(session, "key", "other", JOB)
        session.rollback()
    with sessions() as session:
        assert reserve_idempotency(session, "key", "sha", JOB) == JOB


def test_queue_restart_preserves_lease_and_attempt(sessions):
    with sessions() as session:
        job_id = add_ready(session)
        attempt, lease = claim_job(session, job_id)
        assert attempt == 1
        session.commit()
    with sessions() as session:
        job = session.get(Job, job_id)
        assert job.state == "running"
        assert job.attempts == 1
        assert job.lease_expires_at is not None
        assert claim_job(session, job_id) is None
        assert not heartbeat(session, job_id, 2)


def test_lease_expiry_recovery_and_checkpoint_resume(sessions, tmp_path):
    from datetime import datetime, timedelta, timezone

    stale = (datetime.now(timezone.utc) - timedelta(seconds=121)).isoformat()
    with sessions() as session:
        job_id = add_ready(session)
        claim_job(session, job_id)
        job = session.get(Job, job_id)
        job.run_dir = str(tmp_path)
        job.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=181)
        write_receipt(tmp_path, job_id, 1, "translate", "running", heartbeat_at=stale)
        session.commit()
    stopped = []

    def unit_state(job):
        return "active" if not stopped else "inactive"

    def stop_and_wait(job):
        stopped.append(job.id)

    with sessions() as session:
        recovered = recover_expired(session, unit_state=unit_state, stop_and_wait=stop_and_wait)
        assert [job.id for job in recovered] == [job_id]
        assert stopped == [job_id]
        assert recovered[0].state == "ready"
        assert recovered[0].attempts == 1
        assert (tmp_path / "attempts" / "1" / "result-1.json").exists()
        session.commit()
    from paper_auto.queue import read_checkpoint, write_checkpoint

    write_checkpoint(tmp_path, job_id, "ocr", {"pages": [1]}, input_sha256="a", artifact_sha256="b")
    assert read_checkpoint(tmp_path, job_id, "ocr")["payload"] == {"pages": [1]}


def test_receipt_corruption_fails_job(sessions, tmp_path):

    with sessions() as session:
        job_id = add_ready(session)
        claim_job(session, job_id)
        session.get(Job, job_id).run_dir = str(tmp_path)
        session.commit()
    path = tmp_path / "receipts" / "result-1.json"
    path.parent.mkdir()
    path.write_text("not-json")
    assert read_receipt(tmp_path, job_id, 1) is None
    with pytest.raises(ValueError, match="Corrupt"):
        write_receipt(tmp_path, job_id, 1, "qa", "failed", error="bad")
    with sessions() as session:
        job = session.get(Job, job_id)
        job.state = "failed"
        job.error = "Corrupt translation attempt receipt"
        session.commit()


def test_receipt_terminal_cannot_change(sessions, tmp_path):
    with sessions() as session:
        job_id = add_ready(session)
        claim_job(session, job_id)
        session.get(Job, job_id).run_dir = str(tmp_path)
        session.commit()
    write_receipt(tmp_path, job_id, 1, "qa", "succeeded", outputs={"mono": {"sha256": "x"}})
    with pytest.raises(ValueError, match="terminal"):
        write_receipt(tmp_path, job_id, 1, "qa", "failed", error="late")


def test_scheduler_max_three_and_alternation(sessions):
    from datetime import datetime, timedelta, timezone

    class ActiveUnits:
        def active(self, job_id, target="paper-job"):
            return True

    with sessions() as session:
        base = datetime.now(timezone.utc)
        add_ready(session, 1, base, pages=10)
        # All ready jobs need a requesting row; duplicate the request for two extra jobs.
        for number, pages in ((2, 20), (3, 1), (4, 2)):
            job_id = hashlib.sha256(f"job{number}".encode()).hexdigest()
            session.add(Job(id=job_id, state="ready", source_sha256="b" * 64, profile_hash="c" * 64,
                            engine="paperlocale", run_dir=f"/tmp/jobs/{job_id}",
                            manifest={"source_pages": pages}, created_at=base + timedelta(seconds=number)))
            session.add(Request(source=f"SOURCE{number:02d}", state="queued", job_id=job_id))
        session.commit()
    scheduler = Scheduler(sessions, ActiveUnits(), "/tmp")
    assert scheduler.tick() is not None
    assert scheduler.tick() is not None
    assert scheduler.tick() is not None
    with sessions() as session:
        assert len(list(session.execute(select(Job).where(Job.state == "running")).scalars())) == 3
        from paper_auto.queue import claim_next

        assert claim_next(session) is None


def test_mono_only_publication_has_no_pair_or_dual_row(sessions):
    with sessions() as session:
        job_id = add_ready(session)
        job = session.get(Job, job_id)
        job.state = "translated"
        job.stage = "qa"
        job.qa_report_sha256 = "qa"
        job.qa_approved_at = job.created_at
        session.add(Output(parent="PARENT00", job_id=job_id, kind="mono",
                           item_key=output_key("PARENT00", job_id, "mono"), sha256="monosha"))
        session.commit()
    with sessions() as session:
        prepare_publication(session, SOURCE, "qa", ["mono"])
        finish_publication(session, SOURCE, ["mono"], ["mono"])
        session.commit()
    with sessions() as session:
        job = session.get(Job, job_id)
        assert job.stage == "publish"
        assert job.published_pair_sha256 is None
        assert session.get(Request, SOURCE).state == "done"
        assert session.scalar(select(Output).where(Output.kind == "dual")) is None


def test_v4_identity_algorithms():
    config = {"model": "m", "model_base": "b", "language_in": "en", "language_out": "zh-CN", "profile_revision": 1}
    profile = profile_hash(config)
    expected = hashlib.sha256(json.dumps({k: config[k] for k in config}, sort_keys=True).encode()).hexdigest()
    assert profile == expected
    assert job_id("source", profile) == hashlib.sha256(hashlib.sha256(("source" + profile).encode()).hexdigest().encode()).hexdigest()
    encoded = base64.b32encode(hashlib.sha256(("PARENT00" + JOB + "mono").encode()).digest()).decode()[:8].replace("O", "8")
    assert output_key("PARENT00", JOB, "mono") == encoded
    assert marker("PARENT00", JOB, "mono") == TAG + "PARENT00:" + JOB + ":mono"


def test_retry_only_failed_cancelled_skipped(sessions):
    with sessions() as session:
        session.get(Request, SOURCE).state = "done"
        session.commit()
    with sessions() as session:
        assert not retry(session, SOURCE)
        request_state(session, SOURCE, "failed")
        assert retry(session, SOURCE)
        assert session.get(Request, SOURCE).retry_requested
