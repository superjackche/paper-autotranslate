import io
import json
import sqlite3
import time
from contextlib import closing
from email.parser import BytesParser
from email.policy import default
from hashlib import sha256
from pathlib import Path

import httpx
import pypdfium2 as pdfium
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from ocr_gateway.agenttools import file_in_inbox
from ocr_gateway.client import OCRClient, verify_callback
from ocr_gateway.config import Settings, read_credential
from ocr_gateway.integrations import stage_openviking
from ocr_gateway.server import create_app

TOKEN = "fixture-consumer-credential-00000001"
OTHER = "fixture-consumer-credential-00000002"
PADDLE = "fixture-upstream-credential-0000001"
CALLBACK = "fixture-callback-credential-0000001"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PDF = {**AUTH, "Content-Type": "application/pdf"}


def pdf(pages: int) -> bytes:
    output = io.BytesIO()
    with pdfium.PdfDocument.new() as document:
        for number in range(1, pages + 1):
            document.new_page(600 + number, 800).close()
        document.save(output)
    return output.getvalue()


def png() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (20, 12), "white").save(output, format="PNG")
    return output.getvalue()


def settings(path: Path, **overrides) -> Settings:
    for name, value in {
        "owner": TOKEN,
        "other": OTHER,
        "paddle": PADDLE,
        "callback": CALLBACK,
    }.items():
        credential = path / name
        credential.write_text(value)
        credential.chmod(0o600)
    values = {
        "state_dir": path / "state",
        "paddle_token_file": path / "paddle",
        "min_free_bytes": 0,
        "poll_seconds": 0.025,
        "scheduler_seconds": 0.01,
        "queue_backoff_seconds": 0.025,
        "callback_backoff_seconds": 0.025,
        "reconcile_seconds": 3,
        "consumers": {
            "openviking": {
                "token_file": path / "owner",
                "callback": {
                    "url": "http://127.0.0.1:9909/events",
                    "secret_file": path / "callback",
                },
            },
            "zotero": {"token_file": path / "other"},
        },
        **overrides,
    }
    return Settings.model_validate(values)


class Upstream:
    def __init__(self):
        self.posts = []
        self.jobs = {}
        self.callbacks = []
        self.hide_batch = False
        self.ambiguous = False
        self.queue_full = 0
        self.drop_pages = False
        self.bad_order = False
        self.embed = False

    def reply(self, data: dict) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "data": data})

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "127.0.0.1":
            assert "authorization" not in request.headers
            event = verify_callback(
                CALLBACK,
                request.headers["x-ocr-timestamp"],
                request.headers["x-ocr-signature"],
                await request.aread(),
            )
            assert event.event_id == request.headers["x-ocr-event"]
            self.callbacks.append(event)
            return httpx.Response(503 if len(self.callbacks) == 1 else 204)
        if request.url.host == "pplines-online.bj.bcebos.com":
            assert "authorization" not in request.headers
            if request.url.path == "/image.png":
                return httpx.Response(200, content=png(), headers={"Content-Type": "image/png"})
            remote_id = request.url.path.split("/")[-1]
            data = "\n".join(json.dumps(item) for item in self.jobs[remote_id]["result"])
            return httpx.Response(200, content=data.encode())

        assert request.url.host == "paddleocr.aistudio-app.com"
        assert request.headers["authorization"] == f"Bearer {PADDLE}"
        if request.method == "POST":
            assert request.url.path == "/api/v2/ocr/jobs"
            message = BytesParser(policy=default).parsebytes(
                b"Content-Type: "
                + request.headers["content-type"].encode()
                + b"\r\n\r\n"
                + await request.aread()
            )
            values = {
                part.get_param("name", header="content-disposition"): part
                for part in message.iter_parts()
            }
            body = values["file"].get_payload(decode=True)
            media_type = values["file"].get_content_type()
            model = values["model"].get_payload()
            batch = values["batchId"].get_payload()
            self.posts.append((body, media_type, batch, model))
            if self.queue_full:
                self.queue_full -= 1
                return httpx.Response(400, json={"errorCode": 10010})
            if media_type == "application/pdf":
                with pdfium.PdfDocument(body) as document:
                    numbers = [round(page.get_width()) - 600 for page in document]
            else:
                assert body == png()
                numbers = [1]
            if self.drop_pages:
                numbers = numbers[:-1]
            key = "ocrResults" if model == "PP-OCRv6" else "layoutParsingResults"
            records = []
            for index, number in enumerate(numbers):
                structured = {
                    "page_index": 0 if self.bad_order else index,
                    "rec_texts": [f"p{number}"],
                }
                record = {"prunedResult": structured}
                if key == "layoutParsingResults":
                    images = (
                        {"imgs/scan.png": "https://pplines-online.bj.bcebos.com/image.png"}
                        if self.embed
                        else {}
                    )
                    text = f"p{number}" + (" ![scan](imgs/scan.png)" if self.embed else "")
                    record["markdown"] = {"text": text, "images": images}
                records.append({"result": {key: [record]}})
            remote_id = f"ocrjob-{len(self.jobs) + 1}"
            self.jobs[remote_id] = {"batch": batch, "result": records}
            if self.ambiguous:
                return httpx.Response(503)
            return self.reply({"jobId": remote_id})

        tail = request.url.path.split("/")[-1]
        if "/batch/" in request.url.path:
            matches = (
                []
                if self.hide_batch
                else [
                    {"jobId": remote} for remote, row in self.jobs.items() if row["batch"] == tail
                ]
            )
            return self.reply({"batchId": tail, "extractResult": matches})
        assert tail in self.jobs
        return self.reply(
            {
                "jobId": tail,
                "state": "done",
                "resultUrl": {
                    "jsonUrl": "https://pplines-online.bj.bcebos.com/" + tail,
                },
            }
        )


def wait_for(
    client: TestClient, job: str, predicate=lambda value: value["status"] in {"succeeded", "failed"}
):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get(f"/v1/jobs/{job}", headers=AUTH)
        assert response.status_code == 200
        if predicate(response.json()):
            return response.json()
        time.sleep(0.01)
    pytest.fail("The test job did not reach the expected state")


def create(client: TestClient, payload: bytes, headers: dict = PDF, suffix: str = "") -> str:
    response = client.post("/v1/jobs" + suffix, headers=headers, content=payload)
    assert response.status_code == 202
    return response.json()["job_id"]


def test_layout_model_default_explicit_and_identity(tmp_path):
    provider = Upstream()
    original = pdf(1)
    with TestClient(create_app(settings(tmp_path), httpx.MockTransport(provider))) as client:
        default = create(client, original, headers={**PDF, "Idempotency-Key": "default-model"})
        explicit = create(client, original, suffix="?layout_model=PaddleOCR-VL-1.8")
        same = client.post(
            "/v1/jobs?layout_model=PaddleOCR-VL-1.6",
            headers={**PDF, "Idempotency-Key": "default-model"}, content=original,
        )
        assert same.status_code == 202
        assert same.json()["job_id"] == default
        assert explicit != default
        assert wait_for(client, explicit)["model"] == "PaddleOCR-VL-1.8"
        assert provider.posts[0][3] == "PaddleOCR-VL-1.6"
        assert provider.posts[-1][3] == "PaddleOCR-VL-1.8"
        result = client.get(f"/v1/jobs/{explicit}/result", headers=AUTH).json()
        assert result["provider_model_evidence"] == {}
        invalid = client.post("/v1/jobs?layout_model=unknown", headers=PDF, content=pdf(1))
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "invalid_model"


def test_provider_model_rejection_is_distinct(tmp_path):
    from ocr_gateway.paddle import Paddle, PaddleError
    (tmp_path / "input.pdf").write_bytes(pdf(1))
    calls = []
    def upstream(request):
        calls.append(request)
        return httpx.Response(400, json={"error": "unsupported model"})
    paddle = Paddle(httpx.AsyncClient(transport=httpx.MockTransport(upstream)), PADDLE, 0)
    import asyncio
    with pytest.raises(PaddleError) as caught:
        asyncio.run(paddle.submit(tmp_path / "input.pdf", "application/pdf", "layout", {}, "batch"))
    assert caught.value.code == "provider_model_rejected"
    def rejected_input(request):
        return httpx.Response(400, json={"error": "invalid PDF"})
    paddle = Paddle(httpx.AsyncClient(transport=httpx.MockTransport(rejected_input)), PADDLE, 0)
    with pytest.raises(PaddleError) as caught:
        asyncio.run(paddle.submit(tmp_path / "input.pdf", "application/pdf", "layout", {}, "batch"))
    assert caught.value.code == "provider_input_rejected"


def test_large_pdf_is_split_and_reassembled_with_local_assets(tmp_path):
    provider = Upstream()
    provider.embed = True
    # A single repeated image verifies the exact localization path without 201 HTTP downloads.
    with TestClient(create_app(settings(tmp_path), httpx.MockTransport(provider))) as client:
        job = create(client, pdf(201), suffix="?assets=false")
        status = wait_for(client, job)
        assert status["status"] == "succeeded"
        assert status["pages_done"] == status["pages_total"] == 201
        counts = []
        for data, media, _, _ in provider.posts:
            assert media == "application/pdf"
            with pdfium.PdfDocument(data) as document:
                counts.append(len(document))
        assert sorted(counts) == [1, 200]
        body = client.get(status["result_path"], headers=AUTH).json()
        assert [page["number"] for page in body["pages"]] == list(range(1, 202))
        assert body["pages"][200]["markdown"].startswith("p201")


def test_small_pdf_bytestream_and_signed_callback_retry(tmp_path):
    provider = Upstream()
    provider.embed = True
    original = pdf(2)
    with TestClient(create_app(settings(tmp_path), httpx.MockTransport(provider))) as client:
        job = create(
            client, original, headers={**PDF, "Idempotency-Key": "receipt-1"}, suffix="?notify=true"
        )
        again = create(
            client, original, headers={**PDF, "Idempotency-Key": "receipt-1"}, suffix="?notify=true"
        )
        assert again == job
        assert (
            client.post(
                "/v1/jobs?notify=true",
                headers={**PDF, "Idempotency-Key": "receipt-1"},
                content=pdf(1),
            ).status_code
            == 409
        )
        status = wait_for(client, job, lambda value: value["callback_status"] == "delivered")
        assert status["source"]["sha256"] == sha256(original).hexdigest()
        assert [post[0] for post in provider.posts] == [original]
        assert len(provider.callbacks) == 2 and provider.callbacks[0] == provider.callbacks[1]
        result = client.get(status["result_path"], headers=AUTH).json()
        md = client.get(result["markdown_path"], headers=AUTH).text
        for page in result["pages"]:
            asset = page["assets"][0]
            assert asset["name"] in md and "imgs/scan.png" not in md
            body = client.get(asset["path"], headers=AUTH).content
            assert body == png() and asset["sha256"] == sha256(body).hexdigest()
        assert client.get(status["result_path"]).status_code == 401
        other = {"Authorization": f"Bearer {OTHER}"}
        assert client.get(status["result_path"], headers=other).status_code == 404
        assert client.get(result["pages"][0]["assets"][0]["path"], headers=other).status_code == 404


def test_selected_pages_and_original_image(tmp_path):
    provider = Upstream()
    with TestClient(create_app(settings(tmp_path), httpx.MockTransport(provider))) as client:
        job = create(client, pdf(6), suffix="?pages=2,4-5&mode=text")
        status = wait_for(client, job)
        assert status["status"] == "succeeded"
        assert status["source"]["page_count"] == 6 and status["pages_done"] == 3
        result = client.get(status["result_path"], headers=AUTH).json()
        assert [(p["number"], p["markdown"]) for p in result["pages"]] == [
            (2, "p2"),
            (4, "p4"),
            (5, "p5"),
        ]
        image = create(client, png(), {**AUTH, "Content-Type": "image/png"})
        assert wait_for(client, image)["status"] == "succeeded"
        assert provider.posts[-1][:2] == (png(), "image/png")


def test_ambiguous_accepted_post_recovers_after_restart_without_second_post(tmp_path):
    provider = Upstream()
    provider.ambiguous = provider.hide_batch = True
    config = settings(tmp_path)
    with TestClient(create_app(config, httpx.MockTransport(provider))) as client:
        job = create(client, pdf(2))
        wait_for(client, job, lambda value: bool(provider.posts))
        assert len(provider.posts) == 1
    provider.hide_batch = False
    with TestClient(create_app(config, httpx.MockTransport(provider))) as client:
        assert wait_for(client, job)["status"] == "succeeded"
        assert len(provider.posts) == 1


def test_empty_reconciliation_fails_without_resubmit(tmp_path):
    provider = Upstream()
    provider.ambiguous = provider.hide_batch = True
    with TestClient(
        create_app(settings(tmp_path, reconcile_seconds=0.1), httpx.MockTransport(provider))
    ) as client:
        job = create(client, pdf(1))
        assert wait_for(client, job)["error"]["code"] == "submission_unknown"
        assert len(provider.posts) == 1


def test_explicit_queue_full_retries_same_bytes_and_batch(tmp_path):
    provider = Upstream()
    provider.queue_full = 1
    with TestClient(create_app(settings(tmp_path), httpx.MockTransport(provider))) as client:
        job = create(client, pdf(2))
        assert wait_for(client, job)["status"] == "succeeded"
        assert len(provider.posts) == 2 and provider.posts[0] == provider.posts[1]


def test_queue_full_exhaustion_fails_job_and_cancels_queued_parts(tmp_path: Path):
    provider = Upstream()
    provider.queue_full = 2
    config = settings(tmp_path, max_inflight=1, layout_pages_per_part=1, queue_full_attempts=2)
    with TestClient(create_app(config, httpx.MockTransport(provider))) as client:
        job = create(client, pdf(2))
        assert wait_for(client, job)["error"]["code"] == "provider_queue_full"
        assert len(provider.posts) == 2 and provider.posts[0] == provider.posts[1]


def test_queue_full_exhaustion_rolls_back_pause_and_retry_on_write_failure(tmp_path: Path):
    provider = Upstream()
    provider.queue_full = 1
    config = settings(tmp_path, max_inflight=1, queue_full_attempts=1, reconcile_seconds=0.1)
    database = config.state_dir / "jobs.sqlite3"
    with TestClient(create_app(config, httpx.MockTransport(provider))) as client:
        with closing(sqlite3.connect(database)) as db:
            db.execute(
                """CREATE TRIGGER fail_terminal_write BEFORE UPDATE ON parts
                   WHEN NEW.status='failed' BEGIN SELECT RAISE(ABORT, 'write failed'); END"""
            )
        job = create(client, pdf(1))
        wait_for(client, job, lambda _: client.get("/healthz").status_code == 503)

    with closing(sqlite3.connect(database)) as db:
        assert db.execute(
            "SELECT status, attempts FROM parts WHERE job_id=?", (job,)
        ).fetchone() == (
            "submitting",
            1,
        )
        assert db.execute("SELECT next_submit FROM scheduler WHERE id=1").fetchone() == (0,)
        db.execute("DROP TRIGGER fail_terminal_write")

    with TestClient(create_app(config, httpx.MockTransport(provider))) as client:
        assert wait_for(client, job)["error"]["code"] == "submission_unknown"
        assert len(provider.posts) == 1


@pytest.mark.parametrize(
    ("field", "code"),
    [
        ("drop_pages", "provider_page_count_mismatch"),
        ("bad_order", "provider_page_order_mismatch"),
    ],
)
def test_non_complete_results_are_never_published(tmp_path, field, code):
    provider = Upstream()
    setattr(provider, field, True)
    with TestClient(create_app(settings(tmp_path), httpx.MockTransport(provider))) as client:
        job = create(client, pdf(2))
        assert wait_for(client, job)["error"]["code"] == code
        assert client.get(f"/v1/jobs/{job}/result", headers=AUTH).status_code == 409


def test_validation_does_not_submit_mismatched_or_oversize_input(tmp_path):
    provider = Upstream()
    with TestClient(
        create_app(settings(tmp_path, max_input_bytes=200), httpx.MockTransport(provider))
    ) as client:
        assert client.post("/v1/jobs", headers=PDF, content=pdf(1)).status_code == 413
        assert client.post("/v1/jobs?pages=3-2", headers=PDF, content=png()).status_code == 422
        job = create(client, png(), PDF)
        assert wait_for(client, job)["error"]["code"] == "input_type_mismatch"
        assert not provider.posts


def test_checksum_mismatch_blocks_external_submission(tmp_path):
    provider = Upstream()
    with TestClient(create_app(settings(tmp_path), httpx.MockTransport(provider))) as client:
        result = client.post(
            "/v1/jobs", headers={**PDF, "X-Content-SHA256": "a" * 64}, content=pdf(1)
        )
        assert (
            result.status_code == 409 and result.json()["error"]["code"] == "source_digest_mismatch"
        )
        assert not provider.posts


def test_agentteams_inbox_restricts_absolute_and_escaped_paths(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    original = tmp_path / "original.pdf"
    original.touch()
    (inbox / "safe.pdf").touch()
    (inbox / "unsafe.pdf").symlink_to(original)
    assert file_in_inbox(inbox, "safe.pdf") == inbox / "safe.pdf"
    for path in (str(original), "../original.pdf", "unsafe.pdf"):
        with pytest.raises(ValueError):
            file_in_inbox(inbox, path)


def test_systemd_readonly_credentials_require_a_private_directory(tmp_path, monkeypatch):
    credential = tmp_path / "credential"
    credential.write_text(TOKEN)
    credential.chmod(0o440)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    with pytest.raises(ValueError):
        read_credential(credential)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    assert read_credential(credential) == TOKEN
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError):
        read_credential(credential)


def test_openviking_stage_excludes_gateway_metadata(tmp_path):
    path = tmp_path / "input.pdf"
    payload = pdf(1)
    path.write_bytes(payload)
    digest = sha256(payload).hexdigest()
    job = "a" * 32
    source = {
        "sha256": digest,
        "page_count": 1,
        "size_bytes": len(payload),
        "media_type": "application/pdf",
    }

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.headers["x-content-sha256"] == digest
            return httpx.Response(
                202,
                json={
                    "job_id": job,
                    "status": "succeeded",
                    "mode": "layout",
                    "model": "PaddleOCR-VL-1.6",
                    "source": source,
                    "pages_total": 1,
                    "pages_done": 1,
                },
            )
        if request.url.path.endswith("/result"):
            return httpx.Response(
                200,
                json={
                    "job_id": job,
                    "mode": "layout",
                    "model": "PaddleOCR-VL-1.6",
                    "source": source,
                    "pages": [{"number": 1, "markdown": "sample", "structured": {}, "assets": []}],
                    "markdown_path": f"/v1/jobs/{job}/markdown",
                },
            )
        assert request.url.path == f"/v1/jobs/{job}/markdown"
        return httpx.Response(200, text="sample\n")

    with OCRClient("http://127.0.0.1", TOKEN) as client:
        client.http.close()
        client.http = httpx.Client(
            base_url="http://127.0.0.1", transport=httpx.MockTransport(respond)
        )
        stage = tmp_path / "native-stage"
        result = stage_openviking(client, path, digest, stage)
        assert result.job_id == job and list(stage.iterdir()) == [stage / "document.md"]
        (stage / "unexpected.json").touch()
        with pytest.raises(ValueError, match="unexpected files"):
            stage_openviking(client, path, digest, stage)
