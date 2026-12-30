"""Generic RFC 4918 WebDAV publisher (independent of Zotero).

Publishes translated PDFs directly into any standard WebDAV folder so they can
be synced with PDF Expert, MarginNote, GoodNotes, Obsidian, iPad Files,
macOS Finder, Nextcloud, or rclone.
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

import httpx

_UNSAFE_CHARS = re.compile(r'[^A-Za-z0-9._\-\u4e00-\u9fff ]+')


def safe_filename(stem: str, suffix: str) -> str:
    cleaned = _UNSAFE_CHARS.sub("_", stem).strip(" ._") or "paper"
    return f"{cleaned[:120]}{suffix}"


class GenericWebDAVPublisher:
    """Minimal RFC 4918 WebDAV uploader with automatic MKCOL directory creation."""

    def __init__(
        self,
        base_url: str,
        *,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 60.0,
        client: httpx.Client | None = None,
    ) -> None:
        if not base_url or not base_url.startswith(("http://", "https://")):
            raise ValueError("WebDAV base_url must be HTTP(S)")
        self.base_url = base_url.rstrip("/")
        self._owns_client = client is None
        auth = (username, password or "") if username else None
        self._client = client or httpx.Client(auth=auth, timeout=timeout, follow_redirects=True)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> GenericWebDAVPublisher:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def ensure_dir(self, remote_dir: str = "") -> None:
        parts = [p for p in remote_dir.strip("/").split("/") if p]
        prefix = self.base_url
        for part in parts:
            prefix = f"{prefix}/{quote(part)}"
            resp = self._client.request("MKCOL", prefix)
            # 201 Created, 405 Method Not Allowed (already exists), 301/200 ok
            if resp.status_code not in {200, 201, 204, 301, 405}:
                resp.raise_for_status()

    def upload_file(self, local_path: Path, remote_name: str, *, remote_dir: str = "") -> str:
        local_path = Path(local_path)
        if not local_path.is_file():
            raise FileNotFoundError(local_path)
        if remote_dir:
            self.ensure_dir(remote_dir)
        sub = "/".join(quote(p) for p in remote_dir.strip("/").split("/") if p)
        target = f"{self.base_url}/{sub}/{quote(remote_name)}" if sub else f"{self.base_url}/{quote(remote_name)}"
        content_type = "application/pdf" if remote_name.endswith(".pdf") else "application/json"
        resp = self._client.put(
            target,
            content=local_path.read_bytes(),
            headers={"Content-Type": content_type},
        )
        if resp.status_code not in {200, 201, 204}:
            resp.raise_for_status()
        return target
