from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from unit.test_coordinator import JOB, SOURCE, Remote, Units, add_job, approve

from paper_auto.config import Settings
from paper_auto.coordinator import Coordinator, create_coordinator
from paper_auto.ir import write_json
from paper_auto.models import Base, DispatchOutbox, Job, Output, QAReport, Request
from paper_auto.publish.zotero import Conflict
from paper_auto.queue import write_receipt


@pytest.fixture
def loopback(tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    units = Units()
    settings = Settings(
        database_url="sqlite://",
        state_dir=tmp_path / "state",
        dispatch_dir=tmp_path / "dispatch",
        backend_token_file=None,
        _env_file=None,
    )
    remote = Remote()
    coordinator = Coordinator(factory, settings, units, remote=remote)
    yield SimpleNamespace(
        factory=factory,
        settings=settings,
        remote=remote,
        coordinator=coordinator,
        units=units,
        tmp=tmp_path,
    )
    engine.dispose()


def test_full_tick_reconciles_receipt_then_publishes_after_approval(loopback):
    root, report, _ = add_job(loopback, status="manual_review")
    loopback.coordinator.tick()
    assert not loopback.remote.calls
    approve(loopback, root, report)
    loopback.coordinator.tick()
    with loopback.factory() as session:
        assert session.get(Request, SOURCE).state == "done"
        assert session.get(Job, JOB).stage == "publish"
        assert all(row.state == "verified" for row in session.query(Output))


def test_shim_spool_round_trip_consumed_without_duplicate_start(loopback):
    from paper_auto.dispatch_shim import DispatchShim

    loopback.units.active_ids.add(JOB)
    commands = []

    def runner(args, **kwargs):
        commands.append(args)
        if args[1:3] == ["show", "--property=ActiveState"]:
            return SimpleNamespace(returncode=0, stdout="active\n")
        return SimpleNamespace(returncode=0, stdout="")

    with loopback.factory() as session:
        session.add(Job(id=JOB, state="running", engine="paperlocale", run_dir="/tmp/job"))
        session.add(DispatchOutbox(job_id=JOB, target="paper-job", command="start"))
        session.commit()
    loopback.coordinator._reconcile_dispatch()
    shim = DispatchShim(loopback.settings.dispatch_dir, runner=runner)
    shim.scan_once()
    loopback.coordinator._reconcile_dispatch()
    loopback.coordinator._reconcile_dispatch()
    assert [args for args in commands if args[1] in {"start", "restart", "stop"}] == []
    with loopback.factory() as session:
        row = session.query(DispatchOutbox).one()
        assert row.state == "dispatched" and row.dispatched_at is not None
        row.state = "pending"
        session.commit()
    loopback.coordinator._reconcile_dispatch()
    assert not (loopback.settings.dispatch_dir / f"{JOB}.json").exists()
    with loopback.factory() as session:
        assert session.query(DispatchOutbox).one().state == "dispatched"


def test_receipt_mismatch_and_publication_conflict_are_terminal(loopback):
    root, report, _ = add_job(loopback)
    loopback.coordinator.reconcile_receipts()
    approve(loopback, root, report)
    with loopback.factory() as session:
        session.get(Job, JOB).qa_report_sha256 = "f" * 64
        finals = (
            session.query(QAReport)
            .filter_by(job_id=JOB, report_type="final")
            .order_by(QAReport.created_at.desc())
            .all()
        )
        for final in finals:
            final.sha256 = "f" * 64
        session.commit()
    with pytest.raises(Conflict, match="QA report hash mismatch"):
        loopback.coordinator.publish_ready()
    with loopback.factory() as session:
        assert session.get(Request, SOURCE).state != "done"
        assert session.get(Job, JOB).state == "translated"


def test_unit_status_adapter_drives_scheduler_refill(loopback):
    job_id = "f" * 64
    status_path = loopback.settings.dispatch_dir / "unit-status.json"
    status_path.parent.mkdir(parents=True)
    write_json(status_path, {"units": {job_id: {"target": "paper-job", "state": "active"}}})
    coordinator = create_coordinator(loopback.factory, loopback.settings)
    root = loopback.tmp / job_id
    root.mkdir()
    write_receipt(root, job_id, 1, "translate", "running")
    with loopback.factory() as session:
        session.add(
            Job(
                id=job_id,
                state="ready",
                source_sha256="a" * 64,
                profile_hash="b" * 64,
                engine="paperlocale",
                run_dir=str(root),
                manifest={"source_pages": 1},
            )
        )
        session.add(Request(source="ABCDEFGH", state="queued", job_id=job_id))
        session.commit()
    assert coordinator.scheduler.tick(resource_available=True).id == job_id
    coordinator.tick(resource_available=True)
    with loopback.factory() as session:
        assert session.get(Job, job_id).state == "running"


def test_run_forever_stop_interrupts_poll_wait(loopback, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def tick(*_args, **_kwargs):
        entered.set()
        release.wait(2)

    monkeypatch.setattr(loopback.coordinator, "tick", tick)
    worker = threading.Thread(target=loopback.coordinator.run_forever, kwargs={"interval": 30})
    worker.start()
    assert entered.wait(1)
    loopback.coordinator.stop()
    release.set()
    worker.join(1)
    assert not worker.is_alive()
