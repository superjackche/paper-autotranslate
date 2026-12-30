"""Offline tests for Zotero-free open standards: /api/v1/documents, OPDS 1.2, CSL-JSON, Watch Folder, Generic WebDAV, and Webhooks."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from paper_auto.api import create_app
from paper_auto.config import Settings
from paper_auto.db import create_db_engine, create_session_factory
from paper_auto.models import Base, Job
from paper_auto.opds import ATOM_NS
from paper_auto.publish.generic_webdav import GenericWebDAVPublisher, safe_filename
from paper_auto.watch_folder import WatchFolderClient, deliver_webhook, sign_webhook


def _make_app(tmp_path: Path):
    db_path = tmp_path / "test.sqlite3"
    engine = create_db_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    sessions = create_session_factory(engine)
    token_file = tmp_path / "backend.token"
    token_file.write_text("test-token\n", encoding="utf-8")
    token_file.chmod(0o600)
    settings = Settings(
        database_url=f"sqlite:///{db_path}",
        state_dir=tmp_path / "state",
        dispatch_dir=tmp_path / "state" / "dispatch",
        backend_token_file=token_file,
        zotero_credentials_file=None,
        webdav_credentials_file=None,
    )
    app = create_app(settings=settings, session_factory=sessions)
    return app, sessions, settings


def test_standalone_document_upload_opds_and_csl_without_zotero(tmp_path: Path) -> None:
    app, sessions, _settings = _make_app(tmp_path)
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-token"}

    # Non-PDF rejected
    bad = client.post("/api/v1/documents", content=b"not a pdf", headers=headers)
    assert bad.status_code == 400

    # Valid PDF accepted without any Zotero or WebDAV credentials
    pdf_bytes = b"%PDF-1.4\n1 0 obj <<>> endobj\n%%EOF\n"
    resp = client.post(
        "/api/v1/documents",
        params={"title": "Attention Is All You Need", "engine": "auto"},
        content=pdf_bytes,
        headers={**headers, "Content-Type": "application/pdf"},
    )
    assert resp.status_code == 202
    body = resp.json()
    job_id = body["job_id"]
    assert len(job_id) == 64

    # Idempotent re-upload returns same job_id
    resp2 = client.post(
        "/api/v1/documents",
        params={"title": "Attention Is All You Need", "engine": "auto"},
        content=pdf_bytes,
        headers={**headers, "Content-Type": "application/pdf"},
    )
    assert resp2.status_code == 202
    assert resp2.json()["job_id"] == job_id

    # Mark translated and place mock outputs so OPDS lists it
    with sessions() as session:
        job = session.get(Job, job_id)
        assert job is not None
        out_dir = Path(job.run_dir) / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "zh.pdf").write_bytes(pdf_bytes)
        (out_dir / "bilingual.pdf").write_bytes(pdf_bytes)
        job.state = "translated"
        job.models = ["Index-Translate-35B-A3B"]
        session.commit()

    # OPDS 1.2 feed & search
    opds_resp = client.get("/opds", headers=headers)
    assert opds_resp.status_code == 200
    assert "opds-catalog" in opds_resp.headers["content-type"]
    root = ET.fromstring(opds_resp.content)
    entries = root.findall(f"{{{ATOM_NS}}}entry")
    assert len(entries) == 1
    assert entries[0].find(f"{{{ATOM_NS}}}title").text == "Attention Is All You Need"
    links = [el.attrib["href"] for el in entries[0].findall(f"{{{ATOM_NS}}}link")]
    assert any(h.endswith(f"/api/v1/jobs/{job_id}/artifacts/outputs/bilingual.pdf") for h in links)
    assert any(h.endswith(f"/api/v1/jobs/{job_id}/artifacts/outputs/zh.pdf") for h in links)
    assert any(h.endswith(f"/api/v1/jobs/{job_id}/csl.json") for h in links)

    # Search filter works
    miss = client.get("/opds/feed.xml", params={"q": "nonexistent"}, headers=headers)
    assert miss.status_code == 200
    assert len(ET.fromstring(miss.content).findall(f"{{{ATOM_NS}}}entry")) == 0

    # CSL-JSON metadata endpoint
    csl = client.get(f"/api/v1/jobs/{job_id}/csl.json", headers=headers)
    assert csl.status_code == 200
    assert "csl+json" in csl.headers["content-type"]
    csl_data = csl.json()
    assert csl_data["id"] == job_id
    assert csl_data["title"] == "Attention Is All You Need"
    assert csl_data["language"] == "zh-CN"


def test_generic_webdav_publisher_and_webhook_signature(tmp_path: Path) -> None:
    seen: list[tuple[str, str, bytes]] = []

    def dav_handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.content))
        if request.method == "MKCOL":
            return httpx.Response(201)
        if request.method == "PUT":
            return httpx.Response(201)
        return httpx.Response(405)

    sample = tmp_path / "demo.pdf"
    sample.write_bytes(b"%PDF-1.4\n%%EOF\n")
    with httpx.Client(transport=httpx.MockTransport(dav_handler)) as mock_client:
        pub = GenericWebDAVPublisher("https://dav.example.test/papers", client=mock_client)
        url = pub.upload_file(sample, safe_filename("Demo Paper", "-zh.pdf"), remote_dir="2026/ai")
    assert url == "https://dav.example.test/papers/2026/ai/Demo%20Paper-zh.pdf"
    assert [m for m, _, _ in seen] == ["MKCOL", "MKCOL", "PUT"]

    # Webhook HMAC-SHA256 signature verification
    hook_headers: dict[str, str] = {}
    hook_body: list[bytes] = []

    def hook_handler(request: httpx.Request) -> httpx.Response:
        hook_headers.update(dict(request.headers))
        hook_body.append(request.content)
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(hook_handler)) as mock_hook:
        code = deliver_webhook(
            "https://hook.example.test/notify",
            {"event": "job.completed", "job_id": "a" * 64},
            secret="super-secret",
            client=mock_hook,
        )
    assert code == 200
    assert hook_headers["x-paper-autotranslate-signature"] == sign_webhook("super-secret", hook_body[0])


def test_watch_folder_submits_and_exports_completed_pdf(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    outbox = tmp_path / "outbox"
    inbox.mkdir()
    pdf_bytes = b"%PDF-1.4\n%%EOF\n"
    (inbox / "sample-paper.pdf").write_bytes(pdf_bytes)
    fake_id = "c" * 64
    state = {"done": False}

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/documents":
            return httpx.Response(202, json={"job_id": fake_id, "state": "queued"})
        if request.method == "GET" and request.url.path == f"/api/v1/jobs/{fake_id}":
            return httpx.Response(200, json={"job_id": fake_id, "state": "translated" if state["done"] else "running"})
        if request.method == "GET" and request.url.path.endswith("/artifacts/outputs/zh.pdf"):
            return httpx.Response(200, content=pdf_bytes)
        if request.method == "GET" and request.url.path.endswith("/artifacts/outputs/bilingual.pdf"):
            return httpx.Response(200, content=pdf_bytes)
        if request.method == "GET" and request.url.path.endswith("/artifacts/qa-report.json"):
            return httpx.Response(200, content=json.dumps({"status": "passed"}).encode())
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(api_handler)) as mock_api:
        watcher = WatchFolderClient(inbox, outbox, api_base="http://api.local", client=mock_api)
        r1 = watcher.scan_once()
        assert r1 == {"submitted": [fake_id], "exported": []}

        state["done"] = True
        r2 = watcher.scan_once()
        assert r2 == {"submitted": [], "exported": [fake_id]}

        # Third scan is idempotent
        r3 = watcher.scan_once()
        assert r3 == {"submitted": [], "exported": []}

    assert (outbox / "sample-paper-zh.pdf").read_bytes() == pdf_bytes
    assert (outbox / "sample-paper-bilingual.pdf").read_bytes() == pdf_bytes
    assert json.loads((outbox / "sample-paper-qa.json").read_text())["status"] == "passed"
