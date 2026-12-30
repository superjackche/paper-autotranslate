from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from paper_auto.api import create_app
from paper_auto.config import Settings
from paper_auto.ir import sha256_file
from paper_auto.models import Base, DispatchOutbox, Job, Output, QAReport, Request


class SourceRemote:
    def __init__(self, data=b"%PDF-test\n%%EOF"):
        self.data = data
        self.source_item = {"key": "SRCXYZ23", "parentItem": "PARENT22", "title": "Paper",
                            "filename": "source.pdf", "version": 0}
        self.items = {"SRCXYZ23": self.source_item, "PARENT22": {"key": "PARENT22", "version": 0}}
        self.calls = []
        self.dav = self

    def item(self, key):
        self.calls.append(("item", key))
        return self.items.get(key)

    def properties(self, key):
        return "0" * 32, 1

    def source(self, key, filename):
        self.calls.append(("source", key, filename))
        return self.data, "0" * 32

    def require_source(self, key, md5, parent):
        self.calls.append(("validate", key, md5, parent))
        return self.items[key]


@pytest.fixture
def source_remote():
    return SourceRemote()


@pytest.fixture
def api(tmp_path, source_remote):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    token_file = tmp_path / "token"
    token_file.write_text("test-token")
    token_file.chmod(0o600)
    settings = Settings(database_url="sqlite://", state_dir=tmp_path / "state",
                        source_archive=tmp_path / "source.tar.gz", backend_token_file=token_file,
                        _env_file=None)
    app = create_app(settings, factory, zotero_remote=source_remote)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, factory=factory, settings=settings,
                              headers={"Authorization": "Bearer test-token"}, tmp=tmp_path)
    engine.dispose()


def add_request(api, key="SRCXYZ23", parent="PARENT22"):
    with api.factory() as session:
        session.add(Request(source=key, parent=parent, title="Paper", state="waiting",
                            source_md5="0" * 32))
        session.commit()


def add_job(api, status="manual_review", job_id="a" * 64):
    root = api.tmp / "state/jobs" / job_id
    root.mkdir(parents=True)
    (root / "outputs").mkdir()
    (root / "outputs/zh.pdf").write_bytes(b"%PDF-test\n%%EOF")
    from paper_auto.identity import canonical_json
    output_sha = sha256_file(root / "outputs/zh.pdf")
    report = {"schema_version": "1.0", "status": status, "blocking_errors": [],
              "warnings": [], "coverage": {}, "protected": {}, "quantities": {},
              "pages": [], "models": {}, "ocr": {}, "engine": {}, "source_sha256": "a" * 64,
              "output_sha256": hashlib.sha256(canonical_json({"mono": output_sha}).encode()).hexdigest(),
              "generated_at": "now"}
    from paper_auto.ir import write_json
    write_json(root / "qa-report.json", report)
    digest = sha256_file(root / "qa-report.json")
    with api.factory() as session:
        session.merge(Request(source="SRCXYZ23", parent="PARENT22", title="Paper", state="queued",
                              job_id=job_id, source_md5="0" * 32))
        session.merge(Job(id=job_id, state="translated", stage="qa", source_sha256="a" * 64,
                          profile_hash="b" * 64, engine="paperlocale", run_dir=str(root),
                          manifest={"outputs": ["mono"]}))
        session.merge(Output(parent="PARENT22", job_id=job_id, kind="mono",
                             item_key="ABCDEFGH" if job_id.startswith("a") else "IJKLMNOP",
                             sha256=output_sha, bytes=12, state="planned"))
        session.add(QAReport(job_id=job_id, report_type="final", status=status, report=report,
                             artifact_path="qa-report.json", sha256=digest))
        session.commit()
    return root, report, digest


def test_auth_public_endpoints_and_legacy_shapes(api):
    assert api.client.get("/healthz").status_code == 200
    assert api.client.get("/updates.json").json() == {
        "addons": {"paper-autotranslate@superjackche.github.io": {"updates": []}}}
    assert api.client.get("/status").status_code == 401
    status = api.client.get("/status", headers=api.headers)
    assert status.status_code == 200
    assert status.json()["requests"] == []
    assert api.client.post("/enqueue", headers=api.headers,
                           json={"keys": ["SRCXYZ23"]}).json() == {"ok": True}
    assert api.client.post("/pause", headers=api.headers, json={"paused": True}).json() == {"ok": True}
    assert api.client.get("/status", headers=api.headers).json()["paused"] is True
    assert api.client.post("/enqueue", headers=api.headers,
                           json={"keys": ["../bad"]}).status_code == 400
    assert api.client.post("/pause", headers=api.headers,
                           json={"paused": "yes"}).status_code == 422


def test_backend_token_requires_private_file(tmp_path):
    settings = Settings(database_url="sqlite://", state_dir=tmp_path / "state",
                        backend_token_file=None, _env_file=None)
    with pytest.raises(RuntimeError, match="token file is required"):
        create_app(settings)


def test_job_idempotency_and_conflict(api):
    add_request(api)
    body = {"source_key": "SRCXYZ23", "idempotency_key": "key-1"}
    first = api.client.post("/api/v1/jobs", headers=api.headers, json=body)
    assert first.status_code == 202, first.text
    again = api.client.post("/api/v1/jobs", headers=api.headers, json=body)
    assert again.json() == first.json()
    conflict = api.client.post("/api/v1/jobs", headers=api.headers,
                               json={**body, "force": True})
    assert conflict.status_code == 409
    with api.factory() as session:
        assert session.query(Job).count() == 1
        assert session.query(DispatchOutbox).one().job_id == first.json()["job_id"]


def test_source_is_acquired_before_dispatch_and_dual_only_allowed(api, source_remote):
    add_request(api)
    response = api.client.post("/api/v1/jobs", headers=api.headers, json={
        "source_key": "SRCXYZ23", "idempotency_key": "dual-only", "outputs": ["dual"]})
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    with api.factory() as session:
        job = session.get(Job, job_id)
        root = Path(job.run_dir)
        assert (root / "source.pdf").read_bytes() == source_remote.data
        assert job.source_sha256 == hashlib.sha256(source_remote.data).hexdigest()
        assert {row.kind for row in session.query(Output)} == {"dual"}
        assert job.manifest["outputs"] == ["dual"]
    assert ("source", "SRCXYZ23", "source.pdf") in source_remote.calls
    assert source_remote.calls.index(("source", "SRCXYZ23", "source.pdf")) < len(source_remote.calls) - 1
    view = api.client.get(f"/api/v1/jobs/{job_id}", headers=api.headers).json()
    assert any(row["url"].endswith("outputs/bilingual.pdf") for row in view["artifacts"])
    status = api.client.get("/status", headers=api.headers).json()
    request_row = next(row for row in status["requests"] if row["source"] == "SRCXYZ23")
    assert request_row["id"] == job_id
    assert request_row["job_id"] == job_id


def test_idempotency_conflict_does_not_create_redo_artifacts(api):
    root, _, _ = add_job(api)
    source_bytes = b"%PDF-test\n%%EOF"
    (root / "source.pdf").write_bytes(source_bytes)
    from paper_auto.models import Job as JobModel
    with api.factory() as session:
        job = session.get(JobModel, "a" * 64)
        job.source_sha256 = hashlib.sha256(source_bytes).hexdigest()
        session.commit()
    body = {"source_key": "SRCXYZ23", "mode": "redo-layout", "idempotency_key": "redo-key"}
    previous_job = "a" * 64
    first = api.client.post("/api/v1/jobs", headers=api.headers, json=body)
    assert first.status_code == 202, first.text
    with api.factory() as session:
        request = session.get(Request, "SRCXYZ23")
        original_job = request.job_id
        generation = request.redo_generation
        assert original_job != previous_job
        assert generation == 1
        assert request.replaces_job == previous_job
        assert request.state == "queued"
    job_roots = set((api.tmp / "state/jobs").iterdir())
    conflict = api.client.post("/api/v1/jobs", headers=api.headers,
                               json={**body, "mode": "redo-translation"})
    assert conflict.status_code == 409
    with api.factory() as session:
        request = session.get(Request, "SRCXYZ23")
        assert request.job_id == original_job
        assert request.redo_generation == generation
        assert request.replaces_job == previous_job
        assert session.query(Job).count() == 2
    assert set((api.tmp / "state/jobs").iterdir()) == job_roots


def test_missing_source_never_creates_runnable_job(api, source_remote):
    add_request(api)
    source_remote.items.clear()
    response = api.client.post("/api/v1/jobs", headers=api.headers,
                               json={"source_key": "SRCXYZ23", "idempotency_key": "missing"})
    assert response.status_code == 409
    with api.factory() as session:
        assert session.query(Job).count() == 0
        assert session.query(DispatchOutbox).count() == 0


def test_job_views_and_artifact_allowlist(api):
    add_request(api)
    created = api.client.post("/api/v1/jobs", headers=api.headers,
                              json={"source_key": "SRCXYZ23", "idempotency_key": "key"}).json()
    job_id = created["job_id"]
    view = api.client.get(f"/api/v1/jobs/{job_id}", headers=api.headers).json()
    assert view["stage"] == "intake" and view["engine"] == "paperlocale"
    assert view["qa"]["status"] == "pending"
    qa = api.client.get(f"/api/v1/jobs/{job_id}/qa", headers=api.headers)
    assert qa.status_code == 404
    root = api.tmp / "state/jobs" / job_id
    root.mkdir(parents=True, exist_ok=True)
    (root / "outputs").mkdir(exist_ok=True)
    (root / "outputs/zh.pdf").write_bytes(b"%PDF-test\n%%EOF")
    (root / "manifest.json").write_text("{}")
    assert api.client.get(f"/api/v1/jobs/{job_id}/artifacts/manifest.json",
                          headers=api.headers).status_code == 200
    assert api.client.get(f"/api/v1/jobs/{job_id}/artifacts/source.pdf",
                          headers=api.headers).status_code == 404
    pdf = api.client.get(f"/api/v1/jobs/{job_id}/artifacts/outputs/zh.pdf", headers=api.headers)
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"


def test_manual_approve_binds_report_and_output_hash(api):
    root, report, digest = add_job(api)
    parsed = api.client.get(f"/api/v1/jobs/{'a' * 64}/qa", headers=api.headers)
    assert parsed.status_code == 200 and parsed.json()["status"] == "manual_review"
    body = {"report_sha256": digest, "reviewed_by": "Reviewer", "decision": "approve", "notes": "checked"}
    response = api.client.post(f"/api/v1/jobs/{'a' * 64}/qa/approve", headers=api.headers, json=body)
    assert response.status_code == 200, response.text
    with api.factory() as session:
        job = session.get(Job, "a" * 64)
        assert job.qa_report_sha256 == digest and job.qa_approved_at is not None
        assert job.stage == "publish"
        accepted = session.query(QAReport).filter_by(report_type="accepted").one()
        assert accepted.report["approval"]["output_sha256"] == report["output_sha256"]
    (root / "outputs/zh.pdf").write_bytes(b"tampered")
    rejected = api.client.post(f"/api/v1/jobs/{'a' * 64}/qa/approve", headers=api.headers,
                               json={**body, "decision": "reject"})
    assert rejected.status_code == 409


def test_reject_blocks_and_blocked_cannot_be_approved(api):
    _, _, digest = add_job(api)
    body = {"report_sha256": digest, "reviewed_by": "Reviewer", "decision": "reject"}
    assert api.client.post(f"/api/v1/jobs/{'a' * 64}/qa/approve", headers=api.headers, json=body).status_code == 200
    with api.factory() as session:
        job = session.get(Job, "a" * 64)
        assert job.state == "failed" and job.stage == "qa"
    add_job(api, status="blocked", job_id="b" * 64)
    root = api.tmp / "state/jobs" / ("b" * 64)
    digest = sha256_file(root / "qa-report.json")
    response = api.client.post(f"/api/v1/jobs/{'b' * 64}/qa/approve", headers=api.headers,
                               json={**body, "report_sha256": digest, "decision": "approve"})
    assert response.status_code == 409
    with api.factory() as session:
        assert session.get(Job, "b" * 64).qa_approved_at is None


def test_preview_manual_review_cannot_be_approved_for_publication(api):
    root, _, digest = add_job(api)
    from paper_auto.models import Job as JobModel
    with api.factory() as session:
        job = session.get(JobModel, "a" * 64)
        job.manifest = {**job.manifest, "mode": "preview"}
        session.commit()
    response = api.client.post(f"/api/v1/jobs/{'a' * 64}/qa/approve", headers=api.headers,
                               json={"report_sha256": digest, "reviewed_by": "Reviewer",
                                     "decision": "approve"})
    assert response.status_code == 409
    with api.factory() as session:
        job = session.get(JobModel, "a" * 64)
        request = session.get(Request, "SRCXYZ23")
        assert job.stage == "qa"
        assert job.qa_approved_at is None
        assert request.state == "queued"


def test_cancel_and_retry(api):
    add_request(api)
    created = api.client.post("/api/v1/jobs", headers=api.headers,
                              json={"source_key": "SRCXYZ23", "idempotency_key": "key"}).json()
    path = f"/api/v1/jobs/{created['job_id']}"
    assert api.client.post(path + "/cancel", headers=api.headers).json()["state"] == "cancelled"
    assert api.client.post(path + "/retry", headers=api.headers).json()["state"] == "queued"
    with api.factory() as session:
        assert session.get(Job, created["job_id"]).state == "ready"
        assert any(row.command == "start" and row.state == "pending"
                   for row in session.query(DispatchOutbox))


def test_models_and_source(api, tmp_path):
    assert api.client.get("/api/v1/models", headers=api.headers).status_code == 200
    (tmp_path / "source.tar.gz").write_bytes(b"archive")
    response = api.client.get("/api/v1/source", headers=api.headers)
    assert response.status_code == 200 and response.content == b"archive"
