"""Watch-folder daemon for Zotero-free academic PDF translation.

Monitors an inbox directory for PDF files, submits them to the standard
``POST /api/v1/documents`` endpoint, polls until completion, exports
``<stem>-zh.pdf``, ``<stem>-bilingual.pdf``, and ``<stem>-qa.json`` into an
outbox directory, and optionally pushes to a generic RFC 4918 WebDAV folder
and/or delivers an HMAC-SHA256 signed webhook.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import signal
import time
from pathlib import Path

import httpx

from .publish.generic_webdav import GenericWebDAVPublisher, safe_filename


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sign_webhook(secret: str, payload: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def deliver_webhook(
    url: str,
    event: dict[str, object],
    *,
    secret: str = "",
    client: httpx.Client | None = None,
) -> int:
    body = json.dumps(event, ensure_ascii=False, sort_keys=True).encode("utf-8")
    headers = {"Content-Type": "application/json", "X-Paper-AutoTranslate-Event": str(event.get("event", "job.completed"))}
    if secret:
        headers["X-Paper-AutoTranslate-Signature"] = sign_webhook(secret, body)
    owns = client is None
    http = client or httpx.Client(timeout=20.0)
    try:
        resp = http.post(url, content=body, headers=headers)
        resp.raise_for_status()
        return resp.status_code
    finally:
        if owns:
            http.close()


class WatchFolderClient:
    """Stateless-restart-safe inbox/outbox watcher backed by a small JSON ledger."""

    def __init__(
        self,
        inbox: Path,
        outbox: Path,
        *,
        api_base: str,
        api_token: str = "",
        engine: str = "auto",
        webhook_url: str = "",
        webhook_secret: str = "",
        webdav_url: str = "",
        webdav_user: str = "",
        webdav_password: str = "",
        client: httpx.Client | None = None,
    ) -> None:
        self.inbox = Path(inbox)
        self.outbox = Path(outbox)
        self.api_base = api_base.rstrip("/")
        self.api_token = api_token
        self.engine = engine
        self.webhook_url = webhook_url
        self.webhook_secret = webhook_secret
        self.webdav_url = webdav_url
        self.webdav_user = webdav_user
        self.webdav_password = webdav_password
        self._owns_client = client is None
        headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}
        self._client = client or httpx.Client(headers=headers, timeout=60.0)
        self._state_path = self.outbox / ".watch-state.json"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _load_state(self) -> dict[str, dict[str, str]]:
        if self._state_path.is_file():
            try:
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except ValueError:
                pass
        return {}

    def _save_state(self, state: dict[str, dict[str, str]]) -> None:
        self.outbox.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self._state_path)

    def submit_pdf(self, pdf_path: Path) -> str:
        data = pdf_path.read_bytes()
        resp = self._client.post(
            f"{self.api_base}/api/v1/documents",
            params={"title": pdf_path.stem, "engine": self.engine},
            content=data,
            headers={"Content-Type": "application/pdf"},
        )
        resp.raise_for_status()
        return str(resp.json()["job_id"])

    def _export_job(self, job_id: str, stem: str) -> dict[str, str]:
        self.outbox.mkdir(parents=True, exist_ok=True)
        exported: dict[str, str] = {}
        mapping = (
            ("outputs/zh.pdf", safe_filename(stem, "-zh.pdf")),
            ("outputs/bilingual.pdf", safe_filename(stem, "-bilingual.pdf")),
            ("qa-report.json", safe_filename(stem, "-qa.json")),
        )
        for artifact_name, out_name in mapping:
            resp = self._client.get(f"{self.api_base}/api/v1/jobs/{job_id}/artifacts/{artifact_name}")
            if resp.status_code == 200:
                dest = self.outbox / out_name
                dest.write_bytes(resp.content)
                exported[artifact_name] = str(dest)
        if self.webdav_url and exported:
            with GenericWebDAVPublisher(
                self.webdav_url, username=self.webdav_user, password=self.webdav_password
            ) as dav:
                for artifact_name, local_file in exported.items():
                    if artifact_name.endswith(".pdf"):
                        dav.upload_file(Path(local_file), Path(local_file).name)
        if self.webhook_url:
            deliver_webhook(
                self.webhook_url,
                {
                    "event": "job.completed",
                    "job_id": job_id,
                    "title": stem,
                    "exported": exported,
                },
                secret=self.webhook_secret,
            )
        return exported

    def scan_once(self) -> dict[str, list[str]]:
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)
        state = self._load_state()
        submitted: list[str] = []
        exported: list[str] = []

        for pdf in sorted(self.inbox.glob("*.pdf")):
            if not pdf.is_file() or pdf.name.startswith("."):
                continue
            digest = sha256_bytes(pdf.read_bytes())
            if digest in state:
                continue
            job_id = self.submit_pdf(pdf)
            state[digest] = {"job_id": job_id, "stem": pdf.stem, "status": "submitted"}
            submitted.append(job_id)

        for digest, record in list(state.items()):
            if record.get("status") == "exported":
                continue
            job_id = record["job_id"]
            resp = self._client.get(f"{self.api_base}/api/v1/jobs/{job_id}")
            if resp.status_code != 200:
                continue
            job_state = resp.json().get("state")
            if job_state in {"translated", "published", "done"}:
                self._export_job(job_id, record["stem"])
                record["status"] = "exported"
                exported.append(job_id)
            elif job_state == "failed":
                record["status"] = "failed"

        self._save_state(state)
        return {"submitted": submitted, "exported": exported}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Paper AutoTranslate Watch Folder daemon")
    parser.add_argument("--inbox", type=Path, default=Path(os.environ.get("PAPER_AUTO_WATCH_INBOX", "/data/inbox")))
    parser.add_argument("--outbox", type=Path, default=Path(os.environ.get("PAPER_AUTO_WATCH_OUTBOX", "/data/outbox")))
    parser.add_argument("--api-base", default=os.environ.get("PAPER_AUTO_API_BASE", "http://127.0.0.1:8892"))
    parser.add_argument("--api-token", default=os.environ.get("PAPER_AUTO_BACKEND_TOKEN", ""))
    parser.add_argument("--engine", default=os.environ.get("PAPER_AUTO_DEFAULT_ENGINE", "auto"))
    parser.add_argument("--webhook-url", default=os.environ.get("PAPER_AUTO_WEBHOOK_URL", ""))
    parser.add_argument("--webhook-secret", default=os.environ.get("PAPER_AUTO_WEBHOOK_SECRET", ""))
    parser.add_argument("--webdav-url", default=os.environ.get("PAPER_AUTO_GENERIC_WEBDAV_URL", ""))
    parser.add_argument("--webdav-user", default=os.environ.get("PAPER_AUTO_GENERIC_WEBDAV_USERNAME", ""))
    parser.add_argument("--webdav-password", default=os.environ.get("PAPER_AUTO_GENERIC_WEBDAV_PASSWORD", ""))
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)

    watcher = WatchFolderClient(
        args.inbox,
        args.outbox,
        api_base=args.api_base,
        api_token=args.api_token,
        engine=args.engine,
        webhook_url=args.webhook_url,
        webhook_secret=args.webhook_secret,
        webdav_url=args.webdav_url,
        webdav_user=args.webdav_user,
        webdav_password=args.webdav_password,
    )
    stop = False

    def _stop(_sig: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        if args.once:
            watcher.scan_once()
            return 0
        while not stop:
            watcher.scan_once()
            time.sleep(args.interval)
    finally:
        watcher.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
