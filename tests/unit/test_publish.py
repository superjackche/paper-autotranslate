from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import fitz
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from paper_auto.backup import BackupError, create_bundle, prune_remote, rclone_copy, select_expired
from paper_auto.identity import output_key
from paper_auto.ir import sha256_file, write_json
from paper_auto.models import Base
from paper_auto.publish.webdav import Conflict as DAVConflict
from paper_auto.publish.webdav import ZoteroDAV, pdf_from_zip
from paper_auto.publish.zotero import Conflict, ZoteroRemote, publish_outputs, replace_redo_outputs


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


class LoopbackDAV(httpx.BaseTransport):
    def __init__(self):
        self.objects = {}
        self.calls = []

    def handle_request(self, request):
        self.calls.append((request.method, request.url.path, dict(request.headers)))
        key = request.url.path.rsplit("/", 1)[-1]
        if request.method == "PUT":
            if key in self.objects:
                return httpx.Response(412)
            self.objects[key] = request.content
            return httpx.Response(201)
        if key not in self.objects:
            return httpx.Response(404)
        return httpx.Response(200, content=self.objects[key])


@pytest.fixture
def dav():
    transport = LoopbackDAV()
    client = httpx.Client(transport=transport, base_url="http://127.0.0.1:8888")
    instance = ZoteroDAV("http://127.0.0.1:8888", {"dav_username": "u", "dav_password": "p"}, client=client)
    yield instance, transport
    instance.close()


def pdf_bytes(text="Text", extra=b""):
    buffer = io.BytesIO()
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((30, 50), text)
        document.save(buffer, no_new_id=True)
    return buffer.getvalue() + extra


def test_zip_unicode_and_unsafe_names():
    data = pdf_bytes()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("%E8%AE%BA%E6%96%87.pdf", data)
    assert pdf_from_zip(buffer.getvalue(), "论文.pdf") == data
    with pytest.raises(ValueError):
        pdf_from_zip(buffer.getvalue(), "../论文.pdf")


def test_dav_exact_order_and_readback(dav):
    instance, transport = dav
    data = pdf_bytes()
    instance.upload("ABCDEFGH", "out.pdf", data, 123)
    methods = [(method, path.rsplit("/", 1)[-1]) for method, path, _ in transport.calls]
    assert methods[:6] == [("GET", "ABCDEFGH.zip"), ("PUT", "ABCDEFGH.zip"),
                           ("GET", "ABCDEFGH.zip"), ("GET", "ABCDEFGH.prop"),
                           ("PUT", "ABCDEFGH.prop"), ("GET", "ABCDEFGH.prop")]
    assert transport.calls[1][2]["if-none-match"] == "*"
    instance.upload("ABCDEFGH", "out.pdf", data, 123)
    with pytest.raises(DAVConflict):
        instance.upload("ABCDEFGH", "out.pdf", pdf_bytes("other", b"\n% distinct\n"), 123)


class LoopbackZotero(httpx.BaseTransport):
    def __init__(self):
        self.items = {}
        self.calls = []

    def handle_request(self, request):
        self.calls.append((request.method, request.url.path))
        key = request.url.path.rsplit("/", 1)[-1]
        if request.method == "GET":
            if key not in self.items:
                return httpx.Response(404)
            return httpx.Response(200, json={"data": self.items[key]})
        if request.method == "POST":
            value = json.loads(request.content)[0]
            self.items[value["key"]] = value
            return httpx.Response(200, json={"successful": {value["key"]: {"version": 1}}})
        if request.method == "DELETE":
            if key in self.items:
                self.items[key]["deleted"] = True
            return httpx.Response(204)
        return httpx.Response(405)


@pytest.fixture
def publication(db, dav, tmp_path):
    remote_transport = LoopbackZotero()
    remote_transport.items["SRCXYZ23"] = {"key": "SRCXYZ23", "parentItem": "PARENT22", "version": 0}
    remote_transport.items["PARENT22"] = {"key": "PARENT22", "version": 0}
    dav[1].objects["SRCXYZ23.prop"] = (
        b'<properties version="1"><mtime>1</mtime><hash>' + b"0" * 32 + b'</hash></properties>')
    remote_client = httpx.Client(transport=remote_transport, base_url="http://127.0.0.1:8889")
    remote = ZoteroRemote("http://127.0.0.1:8889", {"user_id": "1", "api_key": "test"},
                          client=remote_client, dav=dav[0])
    root = tmp_path / ("a" * 64)
    (root / "outputs").mkdir(parents=True)
    data = pdf_bytes()
    (root / "outputs/zh.pdf").write_bytes(data)
    write_json(root / "qa-report.json", {"status": "passed"})
    write_json(root / "manifest.json", {"job_id": "a" * 64, "source_sha256": "b" * 64,
                                       "outputs": ["mono"]})
    with db() as session:
        session.merge(__import__("paper_auto.models", fromlist=["Request"]).Request(
            source="SRCXYZ23", parent="PARENT22", title="Paper", state="queued", job_id="a" * 64,
            source_md5="0" * 32))
        session.merge(__import__("paper_auto.models", fromlist=["Job"]).Job(
            id="a" * 64, state="translated", stage="qa", source_sha256="b" * 64,
            profile_hash="c" * 64, engine="paperlocale", run_dir=str(root),
            qa_report_sha256=sha256_file(root / "qa-report.json"), manifest={"outputs": ["mono"]}))
        session.merge(__import__("paper_auto.models", fromlist=["Output"]).Output(
            parent="PARENT22", job_id="a" * 64, kind="mono", item_key=output_key("PARENT22", "a" * 64, "mono"),
            sha256=sha256_file(root / "outputs/zh.pdf"), bytes=len(data), mtime_ms=100, state="planned"))
        # Approval is part of the publication prerequisite, not a cloud side effect.
        from paper_auto.models import utcnow
        session.get(__import__("paper_auto.models", fromlist=["Job"]).Job, "a" * 64).qa_approved_at = utcnow()
        session.commit()
    yield SimpleNamespace(db=db, remote=remote, root=root, data=data, transport=remote_transport, dav=dav)
    remote.close()


def test_mono_only_publication_and_pair_semantics(publication):
    from paper_auto.queue import record_publication
    with publication.db() as session:
        result = publish_outputs(session, publication.remote, publication.root,
                                 required_kinds=["mono"], record_event=record_publication)
        assert set(result) == {"mono"}
        job = session.get(__import__("paper_auto.models", fromlist=["Job"]).Job, "a" * 64)
        output = session.query(__import__("paper_auto.models", fromlist=["Output"]).Output).one()
        assert output.state == "verified" and job.published_pair_sha256 is None
        request = session.get(__import__("paper_auto.models", fromlist=["Request"]).Request, "SRCXYZ23")
        assert request.state == "done"
    calls = publication.transport.calls
    key = output_key("PARENT22", "a" * 64, "mono")
    assert calls[-2:] == [("POST", "/users/1/items"), ("GET", f"/users/1/items/{key}")]


def test_pair_publication_finalizes_after_both_verified(publication):
    from paper_auto.identity import output_key
    from paper_auto.models import Job, Output, Request
    with publication.db() as session:
        dual = pdf_bytes("Dual", b"\n% dual\n")
        (publication.root / "outputs/bilingual.pdf").write_bytes(dual)
        session.get(Job, "a" * 64).manifest = {"outputs": ["mono", "dual"]}
        session.add(Output(parent="PARENT22", job_id="a" * 64, kind="dual",
                           item_key=output_key("PARENT22", "a" * 64, "dual"),
                           sha256=sha256_file(publication.root / "outputs/bilingual.pdf"),
                           bytes=len(dual), mtime_ms=100, state="planned"))
        session.commit()
    with publication.db() as session:
        result = publish_outputs(session, publication.remote, publication.root,
                                 required_kinds=["mono", "dual"])
        assert set(result) == {"mono", "dual"}
        job = session.get(Job, "a" * 64)
        assert job.published_pair_sha256
        assert session.get(Request, "SRCXYZ23").state == "done"
        assert {row.state for row in session.query(Output)} == {"verified"}


def test_unapproved_publication_never_calls_cloud(publication):
    from paper_auto.models import Job
    with publication.db() as session:
        session.get(Job, "a" * 64).qa_approved_at = None
        session.commit()
    before = len(publication.transport.calls), len(publication.dav[1].calls)
    with publication.db() as session, pytest.raises(Conflict, match="qa_not_approved"):
        publish_outputs(session, publication.remote, publication.root, required_kinds=["mono"])
    assert before == (len(publication.transport.calls), len(publication.dav[1].calls))


def test_source_parent_revalidation_blocks(publication):
    from paper_auto.models import Job
    with publication.db() as session:
        session.get(Job, "a" * 64).manifest = {"outputs": ["mono"]}
        session.commit()
    publication.transport.items["SRCXYZ23"]["parentItem"] = "OTHER222"
    with publication.db() as session, pytest.raises(Conflict, match="Source parent changed"):
        publish_outputs(session, publication.remote, publication.root, required_kinds=["mono"])


def test_pair_publication_requires_both_verified(publication):
    from paper_auto.models import Job, Output, Request
    with publication.db() as session:
        job = session.get(Job, "a" * 64)
        job.manifest = {"outputs": ["mono", "dual"]}
        request = session.get(Request, "SRCXYZ23")
        request.state = "queued"
        session.add(Output(parent="PARENT22", job_id="a" * 64, kind="dual", item_key="IJKLMNOP",
                           sha256="0" * 64, state="planned"))
        session.commit()
    with publication.db() as session, pytest.raises(Conflict):
        publish_outputs(session, publication.remote, publication.root, required_kinds=["mono", "dual"])


def test_redo_replacement_only_after_new_pair(publication):
    from paper_auto.models import Job, Output, Request
    with publication.db() as session:
        old = "d" * 64
        session.add(Job(id=old, state="translated", stage="publish", source_sha256="b" * 64,
                        profile_hash="c" * 64, engine="paperlocale", run_dir="/tmp/old",
                        published_pair_sha256="verified"))
        for kind, key in (("mono", "OLDMONO1"), ("dual", "OLDDUAL1")):
            session.add(Output(parent="PARENT22", job_id=old, kind=kind, item_key=key,
                               sha256="0" * 64, state="verified"))
        request = session.get(Request, "SRCXYZ23")
        request.replaces_job = old
        session.get(Job, "a" * 64).published_pair_sha256 = "not-yet"
        session.commit()
        with pytest.raises(Conflict):
            replace_redo_outputs(session, publication.remote, "SRCXYZ23", old)
        old_outputs = session.query(Output).filter_by(job_id=old).all()
        assert {row.state for row in old_outputs} == {"verified"}


class DumpRunner:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        if self.fail:
            return SimpleNamespace(returncode=1, stderr=b"failed")
        if command[0] == "pg_dumpall":
            kwargs["stdout"].write(b"globals")
        else:
            destination = Path(command[command.index("-f") + 1])
            destination.write_bytes(b"dump")
        return SimpleNamespace(returncode=0, stderr=b"")


def test_backup_complete_bundle_and_interruption(tmp_path):
    runner = DumpRunner()
    manifest = create_bundle(tmp_path / "backups", "20261205T010203Z", command_runner=runner)
    bundle = tmp_path / "backups/20261205T010203Z"
    assert manifest["quiesced"] is False
    assert (bundle / "database.dump").read_bytes() == b"dump"
    assert (bundle / "globals.sql").read_bytes() == b"globals"
    assert not list(bundle.rglob("*.part"))
    assert runner.calls[0][:3] == ["pg_dump", "-h", "/backup/socket"]
    assert runner.calls[1][:3] == ["pg_dumpall", "-h", "/backup/socket"]
    with pytest.raises(Exception):
        create_bundle(tmp_path / "backups", "20261205T010204Z", command_runner=DumpRunner(fail=True))
    assert list((tmp_path / "backups").iterdir()) == [bundle]


def test_backup_requires_quiesced(db, tmp_path):
    from paper_auto.models import Job
    with db() as session:
        session.add(Job(id="a" * 64, state="running"))
        session.commit()
    with pytest.raises(Exception, match="quiesced"):
        create_bundle(tmp_path, "20261205T010203Z", session_factory=db, command_runner=DumpRunner(),
                      require_quiesced=True)
    assert list(tmp_path.iterdir()) == []


def test_backup_excludes_in_progress_artifacts(db, tmp_path):
    from paper_auto.models import Job
    root = tmp_path / "job"
    root.mkdir()
    (root / "source.pdf").write_bytes(b"source")
    (root / "checkpoints").mkdir()
    (root / "checkpoints/intake.json").write_text("{}")
    with db() as session:
        session.add(Job(id="a" * 64, state="ready", run_dir=str(root), attempts=0))
        session.commit()
    result = create_bundle(tmp_path / "backups", "20261205T010203Z", session_factory=db,
                           command_runner=DumpRunner(), state_dir=tmp_path)
    assert result["excluded_in_progress"] == ["job/checkpoints/intake.json", "job/source.pdf"]


def test_rclone_upload_and_download_verify(tmp_path):
    bundle = tmp_path / "remote" / "20261205T010203Z"
    create_bundle(bundle.parent, bundle.name, command_runner=DumpRunner())
    store = {}
    def runner(command, **kwargs):
        if command[1] == "copy" and str(bundle) == command[2]:
            for path in bundle.rglob("*"):
                if not path.is_file():
                    continue
                store[command[3] + "/" + path.relative_to(bundle).as_posix()] = path.read_bytes()
            return SimpleNamespace(returncode=0)
        destination = Path(command[3])
        for remote_path, data in store.items():
            if remote_path.startswith(command[2] + "/"):
                path = destination / remote_path.rsplit("/", 1)[-1]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        return SimpleNamespace(returncode=0)
    result = rclone_copy(bundle, "dav:paper-auto-v5-backup", runner=runner,
                         verify_root=tmp_path / "verify")
    assert result["status"] == "verified"
    assert (tmp_path / "verify" / bundle.name / "database.dump").read_bytes() == b"dump"


def test_rclone_failure_never_prunes_old_backups(tmp_path):
    bundle = tmp_path / "20261205T010203Z"
    create_bundle(tmp_path, bundle.name, command_runner=DumpRunner())
    def failing_runner(command, **kwargs):
        return type("Result", (), {"returncode": 1})()
    with pytest.raises(BackupError, match="upload failed"):
        rclone_copy(bundle, "dav:paper-auto-v5-backup", runner=failing_runner,
                    verify_root=tmp_path / "verify")
    assert bundle.is_dir()


def test_retention_keeps_latest_and_periods():
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    manifests = [{"path": f"paper-auto-v5-backup/{number}", "status": "complete",
                  "created_at": (now - timedelta(days=number * 90)).isoformat()}
                 for number in range(1, 49)]
    manifests.append({"path": "paper-auto-v5-backup/ancient", "status": "complete",
                      "created_at": "2020-01-01T00:00:00+00:00"})
    expired = select_expired(manifests, daily=30, weekly=12, monthly=12, now=now)
    assert "paper-auto-v5-backup/1" not in expired
    assert "paper-auto-v5-backup/30" in expired
    assert "paper-auto-v5-backup/29" not in expired
    assert len(expired) > 0
    deleted = []
    result = prune_remote(manifests, delete=lambda path: deleted.append(path) or True,
                          restore_sample=lambda: True, now=now)
    assert result["deleted"] == expired and deleted == expired
    with pytest.raises(Exception, match="Restore sample"):
        prune_remote(manifests, delete=lambda path: pytest.fail("must not delete"),
                     restore_sample=lambda: False, now=now)
