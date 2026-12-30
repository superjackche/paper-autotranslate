"""The scheduler must honour the configured parallel-job limit.

Before this test the limit was hard-coded to three in both ``claim_next`` and
``Scheduler.tick``, so ``PAPER_AUTO_MAX_PARALLEL_JOBS`` had no effect and
submitted papers waited in ``ready`` while the drip-feeder counted them as
running.
"""

import hashlib

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from paper_auto.models import Base, Job, Request
from paper_auto.queue import claim_next
from paper_auto.scheduler import Scheduler


@pytest.fixture
def sessions():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    yield factory
    engine.dispose()


def add_job(session, number, state):
    job_id = hashlib.sha256(f"parallel-{number}".encode()).hexdigest()
    source = f"SOURCE{number:03d}"
    session.add(
        Job(
            id=job_id, state=state, source_sha256="b" * 64, profile_hash="c" * 64,
            engine="paperlocale", run_dir=f"/tmp/jobs/{job_id}",
            manifest={"source_pages": 1},
        )
    )
    session.add(Request(source=source, parent=f"PARENT{number:03d}", state="queued", job_id=job_id))
    session.flush()
    return job_id


class Units:
    def active(self, job_id, target="paper-job"):
        return True


def test_claim_next_default_limit_is_three(sessions):
    with sessions() as session:
        for number in range(3):
            add_job(session, number, "running")
        add_job(session, 99, "ready")
        session.commit()
        assert claim_next(session) is None


def test_claim_next_honours_configured_limit(sessions):
    with sessions() as session:
        for number in range(3):
            add_job(session, number, "running")
        ready = add_job(session, 99, "ready")
        session.commit()
        claimed = claim_next(session, max_parallel=5)
        assert claimed is not None and claimed.id == ready


def test_claim_next_blocks_at_configured_limit(sessions):
    with sessions() as session:
        for number in range(5):
            add_job(session, number, "running")
        add_job(session, 99, "ready")
        session.commit()
        assert claim_next(session, max_parallel=5) is None


def test_claim_next_clamps_non_positive_limit(sessions):
    """A non-positive limit must never open the queue; it clamps to one."""
    with sessions() as session:
        add_job(session, 0, "running")
        add_job(session, 99, "ready")
        session.commit()
        assert claim_next(session, max_parallel=0) is None
        assert claim_next(session, max_parallel=-5) is None


def test_scheduler_tick_uses_configured_limit(sessions, tmp_path):
    with sessions() as session:
        for number in range(3):
            add_job(session, number, "running")
        add_job(session, 99, "ready")
        session.commit()

    scheduler = Scheduler(sessions, Units(), tmp_path, max_parallel=5)
    claimed = scheduler.tick()
    assert claimed is not None

    with sessions() as session:
        for number in range(10, 12):
            add_job(session, number, "running")
        session.commit()
    assert scheduler.tick() is None


def test_scheduler_tick_default_limit_blocks_at_three(sessions, tmp_path):
    with sessions() as session:
        for number in range(3):
            add_job(session, number, "running")
        add_job(session, 99, "ready")
        session.commit()

    scheduler = Scheduler(sessions, Units(), tmp_path)
    assert scheduler.tick() is None
