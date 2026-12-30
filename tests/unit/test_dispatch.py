
import pytest

from paper_auto.dispatch import (
    DispatchRequest,
    parse_spool,
    reconcile_request,
    validate_dispatch,
    write_spool,
)
from paper_auto.scheduler import Scheduler

JOB = "a" * 64


def test_dispatch_rejects_unknown_fields_and_ids(tmp_path):
    with pytest.raises(ValueError):
        validate_dispatch({"job_id": JOB, "target": "paper-job", "command": "start", "extra": True})
    with pytest.raises(ValueError):
        validate_dispatch({"job_id": "../x", "target": "paper-job", "command": "start"})
    with pytest.raises(ValueError):
        validate_dispatch({"job_id": JOB, "target": "root", "command": "start"})
    path = write_spool(tmp_path, {"job_id": JOB, "target": "paper-compat", "command": "restart"})
    assert parse_spool(path).unit == f"paper-compat@{JOB}.service"


def test_duplicate_dispatch_reconciles_active_unit():
    request = DispatchRequest(JOB, "paper-job", "start")
    assert reconcile_request(request, "active") == "dispatched"
    assert reconcile_request(request, "activating") == "dispatched"
    assert reconcile_request(request, "inactive") == "start"
    assert reconcile_request(DispatchRequest(JOB, "paper-job", "restart"), "active") == "dispatched"


def test_spool_reconstruction_is_idempotent(tmp_path):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from paper_auto.models import Base, DispatchOutbox, Job

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        session.add(Job(id=JOB, state="running", engine="paperlocale", run_dir="/tmp/job"))
        session.add(DispatchOutbox(job_id=JOB, target="paper-job", command="start"))
        session.commit()

    class Units:
        def active(self, job_id, target="paper-job"):
            return True

    scheduler = Scheduler(factory, Units(), tmp_path)
    assert scheduler.reconstruct_spool(tmp_path) == [{"job_id": JOB, "target": "paper-job", "command": "start"}]
    assert scheduler.reconstruct_spool(tmp_path) == [{"job_id": JOB, "target": "paper-job", "command": "start"}]
    scheduler.complete_dispatch(JOB)
    assert scheduler.reconstruct_spool(tmp_path) == []
    with factory() as session:
        row = session.scalar(select(DispatchOutbox))
        assert row.state == "dispatched"
        assert row.dispatched_at is not None
