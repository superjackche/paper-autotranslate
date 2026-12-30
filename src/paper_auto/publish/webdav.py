"""Zotero WebDAV ZIP/property protocol with immutable create and full readback."""
from __future__ import annotations

import hashlib
import io
import re
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import httpx


class Conflict(ValueError):
    pass


class Deferred(RuntimeError):
    def __init__(self, message: str, seconds: int = 60):
        super().__init__(message)
        self.seconds = seconds


def pdf_from_zip(blob: bytes, filename: str, max_expanded_bytes: int = 512 * 1024 * 1024) -> bytes:
    if not filename or Path(filename).name != filename or "\\" in filename:
        raise ValueError("Unsafe attachment filename")
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            infos = archive.infolist()
            if sum(info.file_size for info in infos) > max_expanded_bytes:
                raise ValueError("Expanded archive exceeds limit")
            matches = [info for info in infos if urllib.parse.unquote(info.filename) == filename]
            if len(matches) != 1:
                raise ValueError("Attachment ZIP does not contain the declared PDF")
            return archive.read(matches[0])
    except zipfile.BadZipFile as exc:
        raise Conflict("Invalid Zotero ZIP") from exc


def parse_properties(content: bytes) -> tuple[str, int]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError("Invalid WebDAV properties XML") from exc
    md5 = root.findtext("hash")
    mtime = root.findtext("mtime")
    if not re.fullmatch(r"[0-9a-f]{32}", md5 or "") or not (mtime or "").isdigit():
        raise ValueError("Invalid Zotero WebDAV properties")
    return md5, int(mtime)


def properties_xml(data: bytes, mtime_ms: int) -> bytes:
    md5 = hashlib.md5(data).hexdigest()  # noqa: S324 - V4 Zotero DAV contract requires MD5.
    return (f'<properties version="1"><mtime>{int(mtime_ms)}</mtime><hash>{md5}</hash>'
            '</properties>').encode()


class ZoteroDAV:
    def __init__(self, base_url: str, credentials: dict[str, str], client: httpx.Client | None = None,
                 max_zip_bytes: int = 512 * 1024 * 1024,
                 max_zip_expanded_bytes: int = 1024 * 1024 * 1024):
        if not base_url.startswith("https://") and not re.match(r"https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::|/|$)", base_url):
            raise ValueError("WebDAV requires HTTPS outside loopback")
        self.base_url = base_url.rstrip("/")
        self.credentials = credentials
        self.client = client or httpx.Client(timeout=120, follow_redirects=False)
        self.max_zip_bytes = max_zip_bytes
        self.max_zip_expanded_bytes = max_zip_expanded_bytes

    def _request(self, key: str, suffix: str, method: str = "GET", **kwargs) -> httpx.Response:
        response = self.client.request(method, f"{self.base_url}/{key}{suffix}",
                                       auth=(self.credentials["dav_username"],
                                             self.credentials["dav_password"]), **kwargs)
        if response.status_code in {408, 409, 425, 429, 500, 502, 503, 504}:
            retry = response.headers.get("Retry-After", "60")
            raise Deferred(f"WebDAV retryable HTTP {response.status_code}",
                           int(retry) if retry.isdigit() else 60)
        if response.status_code not in {200, 201, 204, 404, 412}:
            raise Conflict(f"WebDAV HTTP {response.status_code}")
        return response

    def properties(self, key: str) -> tuple[str, int]:
        response = self._request(key, ".prop")
        if response.status_code == 404:
            raise Deferred("Waiting for source attachment upload")
        return parse_properties(response.content)

    def source(self, key: str, filename: str) -> tuple[bytes, str]:
        before = self.properties(key)
        response = self._request(key, ".zip")
        if response.status_code == 404:
            raise Deferred("Waiting for source attachment ZIP")
        if len(response.content) > self.max_zip_bytes:
            raise Conflict("Source archive exceeds limit")
        data = pdf_from_zip(response.content, filename, self.max_zip_expanded_bytes)
        validate_pdf(data)
        if hashlib.md5(data).hexdigest() != before[0] or self.properties(key) != before:  # noqa: S324
            raise Deferred("Source upload still changing")
        return data, before[0]

    def upload(self, key: str, filename: str, data: bytes, mtime_ms: int) -> None:
        """Create immutable ZIP, read full PDF, create prop, read prop back."""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(filename, data)
        blob = buffer.getvalue()
        current = self._request(key, ".zip")
        if current.status_code == 200:
            existing = pdf_from_zip(current.content, filename, self.max_zip_expanded_bytes)
            if hashlib.sha256(existing).digest() != hashlib.sha256(data).digest():
                raise Conflict("Cloud output bytes conflict")
        elif current.status_code == 404:
            response = self._request(key, ".zip", "PUT", content=blob, headers={"If-None-Match": "*"})
            if response.status_code == 412:
                raise Deferred("Output already appeared; reconcile on next pass")
        readback = self._request(key, ".zip")
        if readback.status_code != 200:
            raise Conflict("Cloud output readback missing")
        actual = pdf_from_zip(readback.content, filename, self.max_zip_expanded_bytes)
        if hashlib.sha256(actual).digest() != hashlib.sha256(data).digest():
            raise Conflict("Cloud output readback mismatch")
        prop = properties_xml(data, mtime_ms)
        existing_prop = self._request(key, ".prop")
        if existing_prop.status_code == 200:
            if parse_properties(existing_prop.content) != parse_properties(prop):
                raise Conflict("Cloud output metadata conflict")
        elif existing_prop.status_code == 404:
            response = self._request(key, ".prop", "PUT", content=prop,
                                     headers={"If-None-Match": "*", "Content-Type": "text/xml"})
            if response.status_code == 412:
                raise Deferred("Output metadata appeared; reconcile on next pass")
        if self.properties(key) != parse_properties(prop):
            raise Conflict("Cloud output property readback mismatch")

    def close(self) -> None:
        self.client.close()


def validate_pdf(data: bytes) -> None:
    if not data[:1024].lstrip().startswith(b"%PDF-") or b"%%EOF" not in data[-65536:]:
        raise ValueError("Incomplete PDF")
