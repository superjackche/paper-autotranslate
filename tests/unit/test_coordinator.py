from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from paper_auto.config import Settings
from paper_auto.coordinator import Coordinator, UnitStatus, create_coordinator
from paper_auto.identity import canonical_json, output_key
from paper_auto.ir import segment_id, sha256_file, write_json, write_jsonl
from paper_auto.models import (
    Base,
    DispatchOutbox,
    Job,
    ModelEvent,
    Output,
    QAReport,
    Request,
    Segment,
    Translation,
)
from paper_auto.queue import get_meta, write_receipt

JOB = "a" * 64
SOURCE = "SRCXYZ23"
PARENT = "PARENT22"
DOC_SHA = "b" * 64


def pdf(path: Path, pages: int = 1) -> bytes:
    document = fitz.open()
    for number in range(pages):
        page = document.new_page(width=612, height=792)
        page.insert_text((72, 72), f"Page {number + 1}")
    data = document.tobytes()
    document.close()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


class Units:
    def __init__(self):
        self.active_ids = set()
        self.stopped = []

    def active(self, job_id, target="paper-job"):
        return job_id in self.active_ids

    def state(self, job_id, target="paper-job"):
        return "active" if job_id in self.active_ids else "inactive"

    def stop_and_wait(self, job_id, target="paper-job"):
        self.stopped.append(job_id)
        self.active_ids.discard(job_id)


class Remote:
    def __init__(self):
        self.calls = []
        self.fail_kind = None
        self.trashed = []
        self.items = {}

    def require_source(self, key, md5, parent):
        self.calls.append(("validate", key, md5, parent))
        return {"key": key, "parentItem": parent}

    def publish(self, **kwargs):
        self.calls.append(("publish", kwargs["kind"]))
        if kwargs["kind"] == self.fail_kind:
            raise RuntimeError("temporary cloud outage")
        self.items[kwargs["kind"]] = kwargs["data"]
        return {
            "item_key": output_key(kwargs["parent"] or "", kwargs["job_id"], kwargs["kind"]),
            "marker": f"paper-auto:{kwargs['parent']}:{kwargs['job_id']}:{kwargs['kind']}",
            "sha256": hashlib.sha256(kwargs["data"]).hexdigest(),
        }

    def trash_output(self, key, marker):
        self.trashed.append(key)


@pytest.fixture
def env(tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    units = Units()
    settings = Settings(
        database_url="sqlite://",
        state_dir=tmp_path / "state",
        dispatch_dir=tmp_path / "dispatch",
        poll_seconds=5,
        backend_token_file=None,
        _env_file=None,
    )
    remote = Remote()
    coordinator = Coordinator(factory, settings, units, remote=remote)
    yield SimpleNamespace(
        factory=factory,
        units=units,
        settings=settings,
        remote=remote,
        coordinator=coordinator,
        tmp=tmp_path,
    )
    engine.dispose()


def add_job(
    env,
    *,
    status="passed",
    outputs=("mono", "dual"),
    job_id=JOB,
    state="running",
    request_state_name="queued",
    preview=False,
    pages=1,
):
    root = env.tmp / "state/v5/jobs" / job_id
    root.mkdir(parents=True)
    mono = pdf(root / "outputs/zh.pdf", pages)
    dual = pdf(root / "outputs/bilingual.pdf", 2 * pages)
    segments = [
        {
            "schema_version": "1.0",
            "document_sha256": DOC_SHA,
            "segment_id": segment_id("Source text"),
            "occurrence_id": "c" * 64,
            "kind": "body",
            "source": "Source text",
            "locations": [{"page": 1, "bbox": [72, 72, 200, 90], "frame_id": "c" * 64}],
            "protected_objects": [],
            "font_style": {"serif": True},
            "glossary_version": "1.0",
        }
    ]
    translations = [
        {
            "schema_version": "1.0",
            "document_sha256": DOC_SHA,
            "occurrence_id": "c" * 64,
            "segment_id": segment_id("Source text"),
            "target": "译文",
            "provider": "index",
            "requested_model": "Index-35B",
            "actual_model": "Index-35B",
            "route_reason": "primary",
            "validation_status": "passed",
            "quality_flags": [],
            "translation_sha256": hashlib.sha256("译文".encode()).hexdigest(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    ]
    write_jsonl(root / "segments.jsonl", segments)
    write_jsonl(root / "translations.jsonl", translations)
    event = {
        "batch_id": "batch-1",
        "occurrence_id": "c" * 64,
        "requested_model": "Index-35B",
        "actual_model": "Index-35B",
        "status": "succeeded",
        "latency_ms": 12,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    write_json(root / "model-events/batch-1.json", event)
    manifest = {
        "schema_version": "1.0",
        "job_id": job_id,
        "source_sha256": DOC_SHA,
        "source_pages": pages,
        "profile_hash": "d" * 64,
        "engine": "paperlocale",
        "preview": preview,
        "mode": "preview" if preview else "translate",
        "model_policy": "preview" if preview else "quality",
        "outputs": list(outputs),
    }
    write_json(root / "manifest.json", manifest)
    hashes = {"mono": hashlib.sha256(mono).hexdigest(), "dual": hashlib.sha256(dual).hexdigest()}
    report = {
        "schema_version": "1.0",
        "status": status,
        "blocking_errors": ["bad"] if status == "blocked" else [],
        "warnings": [],
        "coverage": {"eligible": 1, "translated": 1, "preserved_exceptions": 0},
        "protected": {"formulas": 0, "objects": 0},
        "quantities": {"expected": 0, "matched": 0},
        "pages": [],
        "models": {},
        "ocr": {},
        "engine": {},
        "source_sha256": DOC_SHA,
        "output_sha256": hashlib.sha256(
            canonical_json({k: hashes[k] for k in outputs}).encode()
        ).hexdigest(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    write_json(root / "qa-report.json", report)
    with env.factory() as session:
        session.merge(
            Request(
                source=SOURCE,
                parent=PARENT,
                title="Paper",
                state=request_state_name,
                job_id=job_id,
                source_md5="0" * 32,
            )
        )
        session.merge(
            Job(
                id=job_id,
                state=state,
                stage="translate" if state == "running" else "qa",
                attempts=1,
                source_sha256=DOC_SHA,
                profile_hash="d" * 64,
                engine="paperlocale",
                run_dir=str(root),
                manifest=manifest,
            )
        )
        session.commit()
    write_receipt(
        root,
        job_id,
        1,
        "qa",
        "succeeded",
        outputs={kind: hashes[kind] for kind in outputs},
        model_events=[event],
    )
    return root, report, hashes


def approve(env, root, report):
    digest = sha256_file(root / "qa-report.json")
    with env.factory() as session:
        job = session.get(Job, JOB)
        job.qa_report_sha256 = digest
        job.qa_approved_at = datetime.now(timezone.utc)
        job.stage = "publish"
        job.state = "translated"
        job.error = ""
        session.add(
            QAReport(
                job_id=JOB,
                report_type="final",
                status="manual_review",
                report=report,
                artifact_path="qa-report.json",
                sha256=digest,
            )
        )
        session.get(Request, SOURCE).state = "publishing"
        session.get(Request, SOURCE).error = ""
        session.get(Request, SOURCE).next_at = datetime.now(timezone.utc)
        session.commit()
    return digest


def test_batched_provider_model_events_are_flattened_per_occurrence(env):
    root, _, _ = add_job(env)
    batch = json.loads((root / "model-events/batch-1.json").read_text())
    batch["requested_model"] = ["Index-35B"]
    batch["actual_model"] = ["Index-35B"]
    batch["occurrences"] = [
        {
            "occurrence_id": "c" * 64,
            "segment_id": batch["occurrence_id"],
            "requested_model": "Index-35B",
            "actual_model": "Index-35B",
            "status": "succeeded",
            "latency_ms": 4,
        },
        {
            "occurrence_id": "d" * 64,
            "segment_id": "other",
            "requested_model": "Index-35B",
            "actual_model": "Index-35B",
            "status": "succeeded",
            "latency_ms": 5,
        },
    ]
    write_json(root / "model-events/batch-1.json", batch)
    env.coordinator.reconcile_receipts()
    with env.factory() as session:
        events = session.query(ModelEvent).order_by(ModelEvent.occurrence_id).all()
        assert [row.occurrence_id for row in events] == ["c" * 64, "d" * 64]
        assert [row.latency_ms for row in events] == [4, 5]
        assert session.get(Job, JOB).models == ["Index-35B"]


def test_receipt_loads_ir_models_outputs_and_queues(env):
    root, report, hashes = add_job(env)
    env.coordinator.reconcile_receipts()
    with env.factory() as session:
        assert session.get(Job, JOB).state == "translated", session.get(Job, JOB).error
        job = session.get(Job, JOB)
        request = session.get(Request, SOURCE)
        segment = session.query(Segment).one()
        translation = session.query(Translation).one()
        event = session.query(ModelEvent).one()
        outputs = session.query(Output).order_by(Output.kind).all()
        final = session.query(QAReport).one()
        assert job.state == "translated" and job.stage == "publish"
        assert request.state == "queued" and request.error == ""
        assert job.models == ["Index-35B"]
        assert segment.source_sha256 == DOC_SHA
        assert translation.target == "译文"
        assert event.status == "succeeded"
        assert [(row.kind, row.sha256, row.state) for row in outputs] == [
            ("dual", hashes["dual"], "planned"),
            ("mono", hashes["mono"], "planned"),
        ]
        assert final.status == "passed" and final.sha256 == sha256_file(root / "qa-report.json")
    env.coordinator.reconcile_receipts()
    with env.factory() as session:
        assert session.query(Segment).count() == 1
        assert session.query(Translation).count() == 1
        assert session.query(ModelEvent).count() == 1


@pytest.mark.parametrize(
    "status,request_name,error",
    [
        ("blocked", "failed", "qa_blocked"),
        ("manual_review", "queued", "manual_review_required"),
    ],
)
def test_blocked_and_manual_review_never_publish(env, status, request_name, error):
    add_job(env, status=status)
    env.coordinator.reconcile_receipts()
    env.coordinator.publish_ready()
    with env.factory() as session:
        job = session.get(Job, JOB)
        request = session.get(Request, SOURCE)
        assert request.state == request_name and request.error == error
        assert job.state == ("failed" if status == "blocked" else "running")
        assert job.stage == "qa"
        if status == "manual_review":
            next_at = job.next_at
            if next_at.tzinfo is None:
                next_at = next_at.replace(tzinfo=timezone.utc)
            assert next_at > datetime.now(timezone.utc)
    assert not env.remote.calls


def test_preview_finishes_without_remote_publication(env):
    add_job(env, preview=True)
    env.coordinator.reconcile_receipts()
    env.coordinator.publish_ready()
    with env.factory() as session:
        assert session.get(Job, JOB).state == "translated"
        request = session.get(Request, SOURCE)
        assert request.state == "skipped" and request.error == "preview"
    assert not env.remote.calls


def test_passed_report_is_machine_approved_and_publishes(env):
    root, _, _ = add_job(env, status="passed")
    env.coordinator.reconcile_receipts()
    with env.factory() as session:
        job = session.get(Job, JOB)
        assert job.stage == "publish" and job.qa_approved_at is not None
        assert job.qa_report_sha256 == sha256_file(root / "qa-report.json")
    env.coordinator.publish_ready()
    with env.factory() as session:
        assert session.get(Request, SOURCE).state == "done"
        assert session.get(Job, JOB).published_pair_sha256
    assert not env.remote.trashed


def test_corrupt_receipt_fails_job_and_request(env):
    root, _, _ = add_job(env)
    (root / "receipts/result-1.json").write_text("{bad")
    env.coordinator.reconcile_receipts()
    with env.factory() as session:
        assert session.get(Job, JOB).state == "failed"
        assert session.get(Job, JOB).error == "Corrupt translation attempt receipt"
        assert session.get(Request, SOURCE).state == "failed"


@pytest.mark.parametrize("outputs", [("mono",), ("dual",)])
def test_publish_requires_approval_and_respects_requested_kinds(env, outputs):
    root, report, hashes = add_job(env, status="manual_review", outputs=outputs)
    env.coordinator.reconcile_receipts()
    env.coordinator.publish_ready()
    assert not env.remote.calls
    approve(env, root, report)
    env.coordinator.publish_ready()
    with env.factory() as session:
        job = session.get(Job, JOB)
        request = session.get(Request, SOURCE)
        rows = session.query(Output).all()
        assert request.state == "done", (
            request.error,
            job.error,
            env.remote.calls,
            [(row.kind, row.state) for row in rows],
        )
        assert [row.kind for row in rows] == list(outputs)
        assert all(row.state == "verified" for row in rows)
        assert job.published_pair_sha256 is None
    assert [call[1] for call in env.remote.calls if call[0] == "publish"] == list(outputs)


def test_partial_publication_resumes_without_repeating_verified_kind(env):
    root, report, _ = add_job(env, status="manual_review")
    env.coordinator.reconcile_receipts()
    approve(env, root, report)
    env.remote.fail_kind = "dual"
    env.coordinator.publish_ready()
    with env.factory() as session:
        request = session.get(Request, SOURCE)
        assert request.state == "publishing" and request.remote_attempts == 1
        assert session.get(Job, JOB).stage == "publish"
        rows = {row.kind: row.state for row in session.query(Output)}
        assert rows == {"mono": "verified", "dual": "planned"}
    env.remote.fail_kind = None
    with env.factory() as session:
        session.get(Request, SOURCE).next_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    env.coordinator.publish_ready()
    assert [call[1] for call in env.remote.calls if call[0] == "publish"] == [
        "mono",
        "dual",
        "dual",
    ]
    with env.factory() as session:
        request = session.get(Request, SOURCE)
        assert request.state == "done" and request.remote_attempts == 0
        assert session.get(Job, JOB).published_pair_sha256


def test_redo_old_pair_retained_until_new_pair_verified(env):
    root, report, _ = add_job(env, status="manual_review")
    env.coordinator.reconcile_receipts()
    approve(env, root, report)
    with env.factory() as session:
        request = session.get(Request, SOURCE)
        request.replaces_job = "e" * 64
        request.redo_generation = 1
        session.add_all(
            [
                Output(
                    parent=PARENT,
                    job_id="e" * 64,
                    kind=kind,
                    item_key=output_key(PARENT, "e" * 64, kind),
                    state="verified",
                    sha256="3" * 64,
                )
                for kind in ("mono", "dual")
            ]
        )
        session.commit()
    env.remote.fail_kind = "mono"
    env.coordinator.publish_ready()
    assert not env.remote.trashed
    env.remote.fail_kind = None
    with env.factory() as session:
        request = session.get(Request, SOURCE)
        request.next_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    env.coordinator.publish_ready()
    assert len(env.remote.trashed) == 2
    with env.factory() as session:
        assert session.get(Request, SOURCE).state == "done"
        assert all(
            row.state == "replaced" for row in session.query(Output).filter_by(job_id="e" * 64)
        )


def test_dispatch_reconstruction_and_duplicate_receipt_are_idempotent(env):
    with env.factory() as session:
        session.add(Job(id=JOB, state="running", engine="paperlocale", run_dir="/tmp/job"))
        session.add(DispatchOutbox(job_id=JOB, target="paper-job", command="start"))
        session.commit()
    env.coordinator._reconcile_dispatch()
    assert (env.settings.dispatch_dir / f"{JOB}.json").is_file()
    dispatched = env.settings.dispatch_dir / "dispatched"
    dispatched.mkdir()
    write_json(
        dispatched / f"{JOB}.receipt",
        {"job_id": JOB, "target": "paper-job", "command": "start", "dispatched_at": 1},
    )
    env.coordinator._reconcile_dispatch()
    env.coordinator._reconcile_dispatch()
    with env.factory() as session:
        row = session.query(DispatchOutbox).one()
        assert row.state == "dispatched" and row.dispatched_at is not None


def test_heartbeat_refreshes_lease_and_stale_running_is_not_terminated(env):
    root, _, _ = add_job(env)
    with env.factory() as session:
        job = session.get(Job, JOB)
        job.state = "running"
        job.attempts = 2
        session.commit()
    write_receipt(
        root, JOB, 2, "translate", "running", heartbeat_at=datetime.now(timezone.utc).isoformat()
    )
    with env.factory() as session:
        session.get(Job, JOB).stage = "translate"
        session.get(Job, JOB).lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    env.coordinator.reconcile_receipts()
    with env.factory() as session:
        job = session.get(Job, JOB)
        assert job.state == "running"
        lease = job.lease_expires_at
        if lease.tzinfo is None:
            lease = lease.replace(tzinfo=timezone.utc)
        assert lease > datetime.now(timezone.utc)
    write_receipt(
        root,
        JOB,
        2,
        "translate",
        "running",
        heartbeat_at=(datetime.now(timezone.utc) - timedelta(seconds=121)).isoformat(),
    )
    env.coordinator.reconcile_receipts()
    with env.factory() as session:
        assert session.get(Job, JOB).state == "running"


def test_scheduler_tick_refills_at_most_one_and_alternates_short_pages(env, tmp_path):
    jobs = []
    for number, pages in enumerate((20, 1, 30), 1):
        job_id = hashlib.sha256(f"job{number}".encode()).hexdigest()
        root = tmp_path / f"jobs/{job_id}"
        root.mkdir(parents=True)
        write_receipt(root, job_id, 1, "translate", "running")
        with env.factory() as session:
            session.add(
                Job(
                    id=job_id,
                    state="ready",
                    created_at=datetime(2026, 1, number),
                    source_sha256=DOC_SHA,
                    profile_hash="d" * 64,
                    engine="paperlocale",
                    run_dir=str(root),
                    manifest={"source_pages": pages},
                )
            )
            request = Request(source=f"SRCXYZ2{number}", state="queued", job_id=job_id)
            session.add(request)
            session.commit()
        jobs.append(job_id)
    env.coordinator.scheduler.tick(resource_available=True)
    with env.factory() as session:
        assert session.get(Job, jobs[0]).state == "running"
        assert get_meta(session, "prefer_short") is True
    env.coordinator.scheduler.tick(resource_available=False)
    with env.factory() as session:
        assert session.get(Job, jobs[1]).state == "ready"
    env.units.active_ids.add(jobs[0])
    env.coordinator.scheduler.tick(resource_available=True)
    with env.factory() as session:
        assert session.get(Job, jobs[1]).state == "running"


def test_unit_status_file_is_read_only_and_fails_closed(tmp_path):
    path = tmp_path / "unit-status.json"
    adapter = UnitStatus(path)
    assert adapter.active(JOB) is False
    write_json(path, {"units": {JOB: {"target": "paper-job", "state": "active"}}})
    assert adapter.active(JOB) is True
    assert adapter.active(JOB, "paper-compat") is False
    path.write_text("not json")
    assert adapter.active(JOB) is False
    path.unlink()
    path.symlink_to(tmp_path / "elsewhere")
    assert adapter.active(JOB) is False


def test_migrated_model_scan_is_opt_in_and_never_silently_uses_9b(env):
    env.settings = Settings(
        database_url="sqlite://",
        state_dir=env.tmp / "state",
        dispatch_dir=env.tmp / "dispatch",
        preferred_model_id="Index-35B",
        backend_token_file=None,
        _env_file=None,
    )
    env.coordinator = create_coordinator(env.factory, env.settings, remote=env.remote)
    for number, models in enumerate((["Index-9B"], []), 1):
        job_id = hashlib.sha256(f"migrated{number}".encode()).hexdigest()
        source = f"SRCXYZ2{number}"
        with env.factory() as session:
            session.add(
                Job(
                    id=job_id,
                    state="translated",
                    stage="qa",
                    source_sha256=DOC_SHA,
                    profile_hash="d" * 64,
                    engine="paperlocale",
                    run_dir=str(env.tmp),
                    models=models,
                    manifest={"model_policy": "primary"},
                )
            )
            session.add(Request(source=source, state="done", job_id=job_id))
            session.commit()
    env.coordinator.tick()
    with env.factory() as session:
        assert session.get(Request, "SRCXYZ21").state == "done"
        assert session.get(Request, "SRCXYZ22").state == "done"
    assert env.coordinator.scan_migrated_models(enabled=True) == 2
    env.coordinator.scan_migrated_models(enabled=True)
    with env.factory() as session:
        degraded = session.get(Request, "SRCXYZ21")
        unknown = session.get(Request, "SRCXYZ22")
        assert degraded.state == unknown.state == "redo"
        assert degraded.error == "degraded_model" and unknown.error == "model_unverified"
        assert degraded.replaces_job and unknown.replaces_job
        assert degraded.redo_generation == unknown.redo_generation == 1
        assert session.get(Job, degraded.job_id).manifest["model_policy"] == "primary"
    assert not env.remote.calls


def test_remote_retry_budget_exhaustion_marks_failed(env):
    root, report, _ = add_job(env, status="manual_review")
    env.coordinator.reconcile_receipts()
    approve(env, root, report)
    env.remote.fail_kind = "mono"
    for attempt in range(1, 6):
        with env.factory() as session:
            session.get(Request, SOURCE).next_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            session.commit()
        env.coordinator.publish_ready()
    with env.factory() as session:
        request = session.get(Request, SOURCE)
        job = session.get(Job, JOB)
        assert request.state == "failed" and request.remote_attempts == 5
        assert job.state == "failed" and job.stage == "publish"


def test_coordinator_factory_and_resource_check(env, tmp_path):
    adapter = create_coordinator(env.factory, env.settings, remote=env.remote)
    assert isinstance(adapter, Coordinator)
    assert adapter.resource_available() is True
    env.settings = Settings(
        database_url="sqlite://",
        state_dir=tmp_path,
        dispatch_dir=tmp_path / "dispatch",
        min_free_bytes=10**30,
        backend_token_file=None,
        _env_file=None,
    )
    adapter = create_coordinator(env.factory, env.settings)
    assert adapter.resource_available() is False


def test_release_only_after_verified_pair(env: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPER_RELEASE_VERIFIED_PDFS", "1")
    root, _, _ = add_job(env, status="passed")
    env.coordinator.reconcile_receipts()
    env.remote.fail_kind = "dual"
    env.coordinator.publish_ready()
    assert (root / "outputs/zh.pdf").is_file()
    assert (root / "outputs/bilingual.pdf").is_file()
    env.remote.fail_kind = None
    with env.factory() as session:
        session.get(Request, SOURCE).next_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    env.coordinator.publish_ready()
    with env.factory() as session:
        assert session.get(Request, SOURCE).state == "done"
        assert session.get(Job, JOB).published_pair_sha256
    assert not (root / "outputs/zh.pdf").exists()
    assert not (root / "outputs/bilingual.pdf").exists()
    assert (root / "qa-report.json").is_file()
