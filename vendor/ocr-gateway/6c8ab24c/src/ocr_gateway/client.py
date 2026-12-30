"""Reusable client and CLI for the versioned gateway interface."""

import argparse
import hmac
import json
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep, time
from urllib.parse import urlsplit

import httpx

from .config import read_credential
from .models import MEDIA_TYPES, CallbackEvent, JobStatus, Mode, Problem, Result

FILE_TYPES = {extension: media for media, (extension, _) in MEDIA_TYPES.items()}
FILE_TYPES.update({".jpeg": "image/jpeg", ".tif": "image/tiff"})
JOB_ID = re.compile(r"[a-f0-9]{32}\Z")
ASSET_NAME = re.compile(r"page-[0-9]{6}-image-[0-9]{4}\.(?:png|jpg|bmp|tiff|webp)\Z")


def callback_signature(secret: str, timestamp: str, body: bytes) -> str:
    return "v1=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, sha256).hexdigest()


def verify_callback(
    secret: str, timestamp: str, signature: str, body: bytes, *, max_age_seconds: int = 300
) -> CallbackEvent:
    if (
        not re.fullmatch(r"[0-9]{1,12}", timestamp)
        or abs(time() - int(timestamp)) > max_age_seconds
        or not re.fullmatch(r"v1=[a-f0-9]{64}", signature)
        or not hmac.compare_digest(signature, callback_signature(secret, timestamp, body))
    ):
        raise ValueError("Invalid OCR callback signature or timestamp")
    return CallbackEvent.model_validate_json(body)


def _chunks(source: Path) -> Iterator[bytes]:
    with source.open("rb") as stream:
        yield from iter(lambda: stream.read(256 * 1024), b"")


class OCRClient:
    def __init__(self, base_url: str, token: str) -> None:
        url = urlsplit(base_url)
        if (
            url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or not (
                url.scheme == "https"
                or (url.scheme == "http" and url.hostname in {"127.0.0.1", "::1", "localhost"})
            )
        ):
            raise ValueError("Use HTTPS or an HTTP loopback gateway")
        self.http = httpx.Client(
            base_url=base_url.rstrip("/"),
            trust_env=False,
            timeout=120,
            headers={"Authorization": f"Bearer {token}"},
        )

    def __enter__(self) -> "OCRClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.http.close()

    @staticmethod
    def _job(job_id: str) -> str:
        if not JOB_ID.fullmatch(job_id):
            raise ValueError("Invalid OCR job ID")
        return f"/v1/jobs/{job_id}"

    @staticmethod
    def _check(response: httpx.Response) -> httpx.Response:
        if response.is_success:
            return response
        try:
            error = response.json()["error"]
            raise Problem(error["code"], error["message"], response.status_code)
        except (ValueError, TypeError, KeyError):
            raise Problem(
                "gateway_error",
                f"Gateway returned HTTP {response.status_code}",
                response.status_code,
            ) from None

    def submit(
        self,
        source: Path,
        *,
        mode: Mode = "layout",
        pages: str = "",
        assets: bool | None = None,
        notify: bool = False,
        idempotency_key: str | None = None,
        source_sha256: str | None = None,
    ) -> JobStatus:
        media = FILE_TYPES.get(source.suffix.lower())
        if media is None:
            raise ValueError("Unsupported input filename extension")
        parameters = {"mode": mode, "pages": pages, "notify": str(notify).lower()}
        if assets is not None:
            parameters["assets"] = str(assets).lower()
        headers = {"Content-Type": media, "Content-Length": str(source.stat().st_size)}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        if source_sha256 is not None:
            headers["X-Content-SHA256"] = source_sha256
        response = self.http.post(
            "/v1/jobs", headers=headers, content=_chunks(source), params=parameters
        )
        return JobStatus.model_validate_json(self._check(response).content)

    def status(self, job_id: str) -> JobStatus:
        reply = self._check(self.http.get(self._job(job_id)))
        return JobStatus.model_validate_json(reply.content)

    def wait(self, job_id: str, *, timeout: float = 18_000, poll_seconds: float = 15) -> JobStatus:
        if poll_seconds <= 0 or timeout <= 0:
            raise ValueError("The timeout and poll interval must be positive")
        deadline = monotonic() + timeout
        while True:
            job = self.status(job_id)
            if job.status in {"succeeded", "failed"}:
                return job
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError(f"OCR job {job_id} is still running; resume with wait")
            sleep(min(poll_seconds, remaining))

    def result(self, job_id: str) -> Result:
        result = self._check(self.http.get(self._job(job_id) + "/result"))
        document = Result.model_validate_json(result.content)
        if document.job_id != job_id:
            raise ValueError("Gateway result does not match the requested job")
        return document

    def export(self, job_id: str, directory: Path, *, include_manifest: bool = True) -> Result:
        result = self.result(job_id)
        base = self._job(job_id)
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        for page in result.pages:
            for asset in page.assets:
                if not ASSET_NAME.fullmatch(asset.name):
                    raise ValueError("Gateway returned an invalid asset name")
                with self.http.stream("GET", f"{base}/assets/{asset.name}") as response:
                    if not response.is_success:
                        response.read()
                        self._check(response)
                    _write_file(
                        directory / asset.name,
                        response.iter_bytes(64 * 1024),
                        (asset.sha256, asset.size_bytes),
                    )
        content = self._check(self.http.get(base + "/markdown")).content
        _write_file(directory / "document.md", iter((content,)))
        if include_manifest:
            _write_file(
                directory / "result.json",
                iter((result.model_dump_json(indent=2).encode() + b"\n",)),
            )
        return result


def _write_file(
    path: Path, chunks: Iterator[bytes], expected: tuple[str, int] | None = None
) -> None:
    import tempfile

    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(name)
    size, digest = 0, sha256()
    try:
        with os.fdopen(fd, "wb") as stream:
            for chunk in chunks:
                size += len(chunk)
                if expected and size > expected[1]:
                    raise ValueError("Gateway asset exceeded the expected size")
                digest.update(chunk)
                stream.write(chunk)
        if expected and (digest.hexdigest(), size) != expected:
            raise ValueError("Gateway asset did not match its declared SHA-256 and size")
        try:
            path.hardlink_to(temporary)
        except FileExistsError:
            from hashlib import file_digest

            with path.open("rb") as existing:
                if file_digest(existing, "sha256").hexdigest() != digest.hexdigest():
                    raise ValueError(
                        "The requested output directory contains different results"
                    ) from None
    finally:
        temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url", default=os.environ.get("OCR_GATEWAY_URL", "http://127.0.0.1:18197")
    )
    parser.add_argument("--token-file", default=os.environ.get("OCR_GATEWAY_TOKEN_FILE"), type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("submit", "parse"):
        submit = commands.add_parser(command)
        submit.add_argument("source", type=Path)
        submit.add_argument("--mode", choices=["layout", "text"], default="layout")
        submit.add_argument("--pages", default="")
        submit.add_argument("--assets", action=argparse.BooleanOptionalAction, default=None)
        submit.add_argument("--notify", action="store_true")
        submit.add_argument("--key")
        if command == "parse":
            submit.add_argument("--output", type=Path, required=True)
    for command in ("status", "wait", "fetch"):
        existing = commands.add_parser(command)
        existing.add_argument("job_id")
        if command == "fetch":
            existing.add_argument("--output", type=Path, required=True)
    translation = commands.add_parser("zotero-pages", help="Fetch aligned layout and text boxes")
    translation.add_argument("source", type=Path)
    translation.add_argument("--pages", required=True, help="Comma-separated 1-based page numbers")
    args = parser.parse_args()
    if args.token_file is None:
        parser.error("Provide --token-file or set OCR_GATEWAY_TOKEN_FILE")
    os.umask(0o077)
    try:
        with OCRClient(args.url, read_credential(args.token_file)) as client:
            match args.command:
                case "zotero-pages":
                    from .integrations import zotero_pages

                    pages = [int(number) for number in args.pages.split(",")]
                    result = zotero_pages(client, args.source, pages)
                    print(json.dumps([asdict(page) for page in result], ensure_ascii=False))
                    return
                case "submit" | "parse":
                    job = client.submit(
                        args.source,
                        mode=args.mode,
                        pages=args.pages,
                        assets=args.assets,
                        notify=args.notify,
                        idempotency_key=args.key,
                    )
                    if args.command == "parse":
                        print(f"OCR job {job.job_id}", file=sys.stderr)
                        job = client.wait(job.job_id)
                        if job.status == "succeeded":
                            client.export(job.job_id, args.output)
                case "status":
                    job = client.status(args.job_id)
                case "wait":
                    job = client.wait(args.job_id)
                case "fetch":
                    client.export(args.job_id, args.output)
                    job = client.status(args.job_id)
            print(job.model_dump_json())
            if job.status == "failed":
                raise SystemExit(1)
    except Problem as exc:
        print(json.dumps({"error": {"code": exc.code, "message": exc.message}}), file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, ValueError, httpx.HTTPError) as exc:
        print(f"OCR command failed: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
