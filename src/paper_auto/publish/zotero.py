"""Verified Zotero publication and post-publication redo replacement."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..identity import canonical_json, output_key
from ..identity import marker as output_marker
from ..ir import sha256_file
from .webdav import ZoteroDAV, parse_properties, properties_xml


class Conflict(ValueError):
    pass


class ZoteroRemote:
    def __init__(self, base_url: str, credentials: dict, client=None, dav: ZoteroDAV | None = None):
        if not base_url.startswith("https://") and not re.match(r"https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::|/|$)", base_url):
            raise ValueError("Zotero API requires HTTPS outside loopback")
        self.base_url = base_url.rstrip("/")
        self.user = str(credentials["user_id"])
        self.credentials = credentials
        self.client = client
        self.dav = dav

    def _api_client(self):
        if self.client is None:
            import httpx
            self.client = httpx.Client(timeout=120, follow_redirects=False)
        return self.client

    def api(self, key: str | None = None, method: str = "GET", **kwargs) -> Any:
        if key is not None and not re.fullmatch(r"[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}", key):
            raise ValueError("Invalid item key")
        url = f"{self.base_url}/users/{self.user}/items" + (f"/{key}" if key else "")
        headers = {"Zotero-API-Version": "3", "Zotero-API-Key": self.credentials["api_key"]}
        headers.update(kwargs.pop("headers", {}))
        response = self._api_client().request(method, url, headers=headers, **kwargs)
        if response.status_code not in {200, 201, 204, 404, 412}:
            raise Conflict(f"Zotero HTTP {response.status_code}")
        return response

    def item(self, key: str) -> dict | None:
        response = self.api(key)
        return None if response.status_code == 404 else response.json()["data"]

    def require_source(self, source_key: str, source_md5: str, parent: str | None) -> dict:
        source = self.item(source_key)
        parent_item = self.item(parent) if parent else None
        if not source or source.get("deleted"):
            raise Conflict("Source removed")
        if source.get("parentItem") != parent or (parent and not parent_item):
            raise Conflict("Source parent changed")
        if self.dav is None:
            raise Conflict("WebDAV client is required for source validation")
        if self.dav.properties(source_key)[0] != source_md5:
            raise Conflict("Source MD5 changed")
        return source

    def publish(self, *, parent: str | None, job_id: str, kind: str, title: str, filename: str,
                data: bytes, mtime_ms: int, source: dict) -> dict:
        if kind not in {"mono", "dual"}:
            raise ValueError("Invalid output kind")
        key = output_key(parent or "", job_id, kind)
        marker = output_marker(parent or "", job_id, kind)
        expected = {
            "itemType": "attachment", "linkMode": "imported_file", "title": title,
            "contentType": "application/pdf", "filename": filename, "tags": [{"tag": marker}],
        }
        if parent:
            expected["parentItem"] = parent
        else:
            expected["collections"] = source.get("collections", [])
        existing = self.item(key)
        if existing and existing.get("deleted"):
            raise Conflict("Output was trashed by user")
        if existing and ((existing.get("parentItem") or None) != parent or any(
                existing.get(field) != value for field, value in expected.items() if field != "tags")):
            raise Conflict("Output item identity conflict")
        if existing and marker not in [tag.get("tag") for tag in existing.get("tags", [])]:
            raise Conflict("Output provenance conflict")
        if self.dav is None:
            raise Conflict("WebDAV client is required")
        self.dav.upload(key, filename, data, mtime_ms)
        # Independent full-object readback precedes metadata visibility.
        readback = self.dav._request(key, ".zip")
        if readback.status_code != 200:
            raise Conflict("Cloud output final ZIP readback missing")
        from .webdav import pdf_from_zip
        final_pdf = pdf_from_zip(readback.content, filename, self.dav.max_zip_expanded_bytes)
        if hashlib.sha256(final_pdf).hexdigest() != sha256_file_bytes(data):
            raise Conflict("Cloud output final PDF SHA mismatch")
        if self.dav.properties(key) != parse_properties(properties_xml(data, mtime_ms)):
            raise Conflict("Cloud output final property readback mismatch")
        if existing is None:
            response = self.api(method="POST", json=[dict(expected, key=key, version=0)],
                                headers={"Zotero-Write-Token": hashlib.sha256(
                                    (key + marker).encode()).hexdigest()[:32]})
            if response.status_code == 412:
                raise RuntimeError("Metadata write outcome needs reconciliation")
            if response.json().get("failed"):
                raise Conflict("Zotero rejected output metadata")
        readback = self.item(key)
        if (not readback or readback.get("deleted")
                or (readback.get("parentItem") or None) != parent
                or marker not in [tag.get("tag") for tag in readback.get("tags", [])]
                or readback.get("filename") != filename):
            raise Conflict("Zotero attachment readback mismatch")
        return {"item_key": key, "marker": marker, "sha256": sha256_file_bytes(data)}

    def trash_output(self, key: str, marker: str) -> None:
        existing = self.item(key)
        if existing is None or existing.get("deleted"):
            return
        if marker not in [tag.get("tag") for tag in existing.get("tags", [])]:
            raise Conflict("Output provenance conflict")
        version = existing.get("version")
        if not isinstance(version, int) or version < 0:
            raise Conflict("Output version is missing")
        response = self.api(key, "DELETE", headers={"If-Unmodified-Since-Version": str(version)})
        if response.status_code not in {204, 404}:
            raise Conflict("Zotero did not confirm output trash")
        check = self.item(key)
        if check and not check.get("deleted"):
            raise Conflict("Zotero output trash readback mismatch")

    def close(self) -> None:
        if self.client is not None:
            self.client.close()
        if self.dav is not None:
            self.dav.close()


def sha256_file_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def publish_outputs(
    session: Any,
    remote: ZoteroRemote,
    job_dir: Path,
    *,
    required_kinds: list[str] | None = None,
    record_event: Callable[..., Any] | None = None,
) -> dict[str, str]:
    """Publish after independent QA/identity checks; commit each verified output.

    The caller commits the QA approval transaction first. This function never
    promotes planned outputs before full ZIP/prop/metadata readback succeeds.
    Redo old outputs are replaced only by the caller after the new pair commits.
    """
    from ..models import Job, Output, Request
    from ..queue import finish_publication

    required_kinds = list(required_kinds or ["mono", "dual"])
    if not required_kinds or set(required_kinds) - {"mono", "dual"}:
        raise ValueError("Invalid required outputs")
    job = session.get(Job, job_dir.name)
    if job is None or not job.qa_report_sha256 or job.qa_approved_at is None:
        raise Conflict("qa_not_approved")
    requests = [row for row in session.query(Request).filter(Request.job_id == job.id).all()
                if row.state in {"publishing", "queued"}]
    if len(requests) != 1:
        raise Conflict("Publishable request is missing or ambiguous")
    request = requests[0]
    manifest = _read_manifest(job_dir)
    if manifest.get("job_id") != job.id or manifest.get("source_sha256") != job.source_sha256:
        raise Conflict("Manifest identity mismatch")
    report_path = job_dir / "qa-report.json"
    if not report_path.is_file() or sha256_file(report_path) != job.qa_report_sha256:
        raise Conflict("QA report hash mismatch")
    remote.require_source(request.source, request.source_md5 or "", request.parent)
    outputs = session.query(Output).filter(Output.job_id == job.id).all()
    by_kind = {output.kind: output for output in outputs}
    published: dict[str, str] = {}
    for kind in required_kinds:
        output = by_kind.get(kind)
        if output is None or not output.sha256:
            raise Conflict(f"Output evidence missing: {kind}")
        relative = f"outputs/{'zh' if kind == 'mono' else 'bilingual'}.pdf"
        path = job_dir / relative
        if not path.is_file() or sha256_file(path) != output.sha256:
            raise Conflict(f"Output file hash mismatch: {kind}")
        if output.parent != (request.parent or "") or output.item_key != output_key(request.parent or "", job.id, kind):
            raise Conflict("Output identity mismatch")
        # Check all required evidence before the first cloud mutation.
    request.state = "publishing"
    job.stage = "publish"
    session.flush()
    if record_event:
        record_event(session, request.parent, job.id, None, "prepare", "succeeded",
                     {"required_kinds": required_kinds})
    for kind in required_kinds:
        output = by_kind[kind]
        data = (job_dir / f"outputs/{'zh' if kind == 'mono' else 'bilingual'}.pdf").read_bytes()
        title = "中文译文" if kind == "mono" else "中英对照"
        if request.parent is None:
            title = f"{request.title} - {title}"
        result = remote.publish(
            parent=request.parent, job_id=job.id, kind=kind, title=title,
            filename=f"{request.parent or job.id}.zh-CN.{kind}.pdf", data=data,
            mtime_ms=int(output.mtime_ms or 0), source=remote.require_source(
                request.source, request.source_md5 or "", request.parent),
        )
        if result["sha256"] != output.sha256 or result["item_key"] != output.item_key:
            raise Conflict("Published identity mismatch")
        if record_event:
            record_event(session, request.parent, job.id, kind, "verified", "succeeded", result)
        output.state = "verified"
        output.bytes = len(data)
        output.published_at = datetime.now(timezone.utc)
        session.commit()
        published[kind] = result["sha256"]
    finish_publication(session, request.source, list(published), required_kinds)
    if set(required_kinds) == {"mono", "dual"}:
        pair_sha = hashlib.sha256(canonical_json({
            kind: by_kind[kind].sha256 for kind in ("mono", "dual")}).encode()).hexdigest()
        job.published_pair_sha256 = pair_sha
    else:
        job.published_pair_sha256 = None
    request.state = "done"
    request.updated_at = datetime.now(timezone.utc)
    session.commit()
    return published


def replace_redo_outputs(session: Any, remote: ZoteroRemote, source: str,
                         previous_job_id: str) -> None:
    """Replace previous pair only after the new pair's verified commit."""
    from ..identity import marker
    from ..models import Job, Output, Request
    from ..queue import replace_redo_outputs as mark_replaced

    request = session.get(Request, source)
    if request is None or request.state != "done" or request.replaces_job != previous_job_id:
        raise Conflict("New pair is not the verified redo")
    job = session.get(Job, request.job_id)
    if job is None or not job.published_pair_sha256:
        raise Conflict("New pair is not verified")
    new_outputs = [row for row in session.query(Output).filter(Output.job_id == job.id).all()
                   if row.state == "verified"]
    if {row.kind for row in new_outputs} != {"mono", "dual"}:
        raise Conflict("New pair is incomplete")
    mark_replaced(session, source, previous_job_id)
    for output in session.query(Output).filter(Output.job_id == previous_job_id,
                                               Output.state == "replaced").all():
        remote.trash_output(output.item_key, marker(output.parent, previous_job_id, output.kind))


def _read_manifest(root: Path) -> dict:
    import json
    try:
        value = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Conflict("Manifest missing or invalid") from exc
    if not isinstance(value, dict):
        raise Conflict("Manifest is not an object")
    return value
