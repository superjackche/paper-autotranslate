"""Durable Zotero paper intake and two-phase WebDAV attachment publication."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile

import httpx

KEY = re.compile(r"^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$")
TAG = "paper-auto:"
TERMINAL = {"done", "skipped", "cancelled", "failed"}


class Deferred(Exception):
    def __init__(self, message, seconds=60):
        super().__init__(message)
        self.seconds = seconds


class RemoteRetry(Deferred):
    """An actual remote attempt failed and counts against the request budget."""


def retry_after(value: str | None) -> float:
    if not value:
        return 0
    if value.isascii() and value.isdecimal() and len(value) <= 10:
        return float(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is not None:
            return max(0, (when - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        pass
    return 0


class Conflict(Exception):
    pass


class MissingPDF(ValueError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def atomic_json(path, data):
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def atomic_bytes(path, data):
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def generated(item):
    return any(t.get("tag", "").startswith(TAG) for t in item.get("tags", [])) or bool(
        re.search(r"(?:[._-](?:mono|dual)(?:[._-]|$)|no_watermark)", item.get("filename", ""), re.I)
    )


def pdf_from_zip(blob, filename, limit):
    if not filename or Path(filename).name != filename or "\\" in filename:
        raise ValueError("Unsafe attachment filename")
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        infos = archive.infolist()
        if sum(i.file_size for i in infos) > limit:
            raise ValueError("Expanded archive exceeds limit")
        # Zotero archives may percent-encode Unicode leaf names.
        matches = [i for i in infos if urllib.parse.unquote(i.filename) == filename]
        if len(matches) != 1:
            raise MissingPDF("Attachment ZIP does not contain the declared PDF")
        return archive.read(matches[0])


def validate_pdf(data):
    if not data[:1024].lstrip().startswith(b"%PDF-") or b"%%EOF" not in data[-65536:]:
        raise ValueError("Incomplete PDF")


class Store:
    def __init__(self, path):
        self.path = str(path)
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS requests(
                source TEXT PRIMARY KEY, parent TEXT, title TEXT DEFAULT '',
                state TEXT NOT NULL DEFAULT 'waiting', job TEXT, source_md5 TEXT,
                next_at REAL DEFAULT 0, error TEXT DEFAULT '', retry_requested INTEGER DEFAULT 0,
                redo_generation INTEGER DEFAULT 0, replaces_job TEXT DEFAULT '',
                remote_attempts INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY, state TEXT NOT NULL, attempts INTEGER DEFAULT 0,
                error TEXT DEFAULT '', models TEXT DEFAULT '', created REAL NOT NULL,
                next_at REAL NOT NULL DEFAULT 0, retry_base_attempt INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS outputs(
                parent TEXT NOT NULL, job TEXT NOT NULL, kind TEXT NOT NULL,
                item_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL DEFAULT 'planned',
                PRIMARY KEY(parent,job,kind));
            """)
            # Additive columns keep the existing queue usable by the previous runtime.
            requests = {r[1] for r in db.execute("PRAGMA table_info(requests)")}
            if "retry_requested" not in requests:
                db.execute("ALTER TABLE requests ADD COLUMN retry_requested INTEGER DEFAULT 0")
            if "redo_generation" not in requests:
                db.execute("ALTER TABLE requests ADD COLUMN redo_generation INTEGER DEFAULT 0")
            if "replaces_job" not in requests:
                db.execute("ALTER TABLE requests ADD COLUMN replaces_job TEXT DEFAULT ''")
            if "remote_attempts" not in requests:
                db.execute("ALTER TABLE requests ADD COLUMN remote_attempts INTEGER NOT NULL DEFAULT 0")
            jobs = {r[1] for r in db.execute("PRAGMA table_info(jobs)")}
            if "models" not in jobs:
                db.execute("ALTER TABLE jobs ADD COLUMN models TEXT DEFAULT ''")
            if "next_at" not in jobs:
                db.execute("ALTER TABLE jobs ADD COLUMN next_at REAL NOT NULL DEFAULT 0")
            if "retry_base_attempt" not in jobs:
                db.execute("ALTER TABLE jobs ADD COLUMN retry_base_attempt INTEGER NOT NULL DEFAULT 0")
            if "source" in {r[1] for r in db.execute("PRAGMA table_info(outputs)")}:
                if db.execute("SELECT COUNT(*) FROM outputs").fetchone()[0]:
                    raise RuntimeError("Prototype output records require reviewed migration")
                db.execute("ALTER TABLE outputs RENAME COLUMN source TO parent")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def meta(self, key, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(value)))

    def enqueue(self, keys):
        if not isinstance(keys, list) or not 1 <= len(keys) <= 100 or any(
            not isinstance(k, str) or not KEY.fullmatch(k) for k in keys
        ):
            raise ValueError("Expected 1-100 Zotero attachment keys")
        with self.connect() as db:
            for key in keys:
                db.execute("INSERT OR IGNORE INTO requests(source,updated) VALUES(?,?)", (key, time.time()))

    def rows(self, sql, params=()):
        with self.connect() as db:
            return [dict(r) for r in db.execute(sql, params)]

    def request(self, source, **values):
        values["updated"] = time.time()
        with self.connect() as db:
            db.execute("UPDATE requests SET " + ",".join(k + "=?" for k in values) + " WHERE source=?",
                       (*values.values(), source))

    def retry(self, source: str) -> bool:
        if not isinstance(source, str) or not KEY.fullmatch(source):
            return False
        with self.connect() as db:
            cursor = db.execute(
                """UPDATE requests SET state='waiting', error='', next_at=0,
                   retry_requested=1, remote_attempts=0, updated=?
                   WHERE source=? AND state IN ('failed','cancelled','skipped')""",
                (time.time(), source),
            )
            return cursor.rowcount == 1

    def status(self):
        return {"paused": self.meta("paused", False), "initialized": self.meta("version") is not None,
                "queue_wait": self.meta("queue_wait", ""), "last_poll": self.meta("last_poll"), "worker_error": self.meta("worker_error", ""), "discovery_error": self.meta("discovery_error", ""),
                "requests": self.rows("SELECT r.source,r.parent,r.title,r.state,r.job,r.error,r.updated,r.redo_generation,r.replaces_job,j.models FROM requests r LEFT JOIN jobs j ON j.id=r.job ORDER BY r.updated DESC LIMIT 200"),
                "counts": self.rows("SELECT state,COUNT(*) AS count FROM requests GROUP BY state")}


class Remote:
    def __init__(self, cfg, credentials):
        self.cfg, self.credentials = cfg, credentials
        self.client = httpx.Client(http2=True, timeout=cfg["request_timeout"], follow_redirects=False)
        self.user = str(credentials["user_id"])
        self.cooldowns: dict[bool, float] = {}

    def request(self, method, url, **kw):
        # API and DAV credentials are intentionally never mixed across origins.
        api = urllib.parse.urlsplit(url).netloc == urllib.parse.urlsplit(self.cfg["zotero_base"]).netloc
        headers = dict(kw.pop("headers", {}))
        if api:
            headers.update({"Zotero-API-Version": "3", "Zotero-API-Key": self.credentials["api_key"]})
        else:
            if not url.startswith(self.cfg["webdav_base"]):
                raise ValueError("Unexpected DAV destination")
            kw["auth"] = (self.credentials["dav_username"], self.credentials["dav_password"])
        remaining = self.cooldowns.get(api, 0) - time.monotonic()
        if remaining > 0:
            raise Deferred("Waiting for remote cooldown", remaining)
        self.wait_backoff()
        response = self.client.request(method, url, headers=headers, **kw)
        if response.status_code in (408, 409, 429, 500, 502, 503, 504):
            delay = retry_after(response.headers.get("Retry-After")) or self.cfg["poll_seconds"]
            if response.status_code in (429, 503) or response.headers.get("Retry-After"):
                self.cooldowns[api] = time.monotonic() + delay
            raise RemoteRetry("Remote retryable HTTP " + str(response.status_code), delay)
        if response.status_code not in (200, 201, 204, 304, 404, 412):
            raise RuntimeError("Remote HTTP " + str(response.status_code))
        backoff = response.headers.get("Backoff")
        if backoff and backoff.isdigit():
            self.backoff_until = time.time() + int(backoff)
        return response

    def api(self, path, method="GET", **kw):
        return self.request(method, self.cfg["zotero_base"] + "/users/" + self.user + path, **kw)

    def item(self, key):
        if not KEY.fullmatch(key):
            raise ValueError("Invalid item key")
        r = self.api("/items/" + key)
        return None if r.status_code == 404 else r.json()["data"]

    def changed(self, since):
        result, start, version = [], 0, None
        while True:
            r = self.api("/items", params={"since": since, "limit": 100, "start": start, "format": "json"})
            current = int(r.headers["Last-Modified-Version"])
            if version is not None and version != current:
                raise Deferred("Library changed while fetching pages")
            version = current
            rows = r.json()
            result.extend(x["data"] for x in rows)
            if len(rows) < 100:
                return result, version
            start += 100
            self.wait_backoff()

    def wait_backoff(self):
        delay = getattr(self, "backoff_until", 0) - time.time()
        if delay > 0:
            time.sleep(delay)

    def dav(self, suffix, method="GET", **kw):
        return self.request(method, self.cfg["webdav_base"] + suffix, **kw)

    def prop(self, key):
        r = self.dav(key + ".prop")
        if r.status_code == 404:
            raise Deferred("Waiting for source attachment upload")
        try:
            root = ET.fromstring(r.content)
        except ET.ParseError as exc:
            raise ValueError("Invalid WebDAV properties XML") from exc
        md5, mtime = root.findtext("hash"), root.findtext("mtime")
        if not re.fullmatch(r"[0-9a-f]{32}", md5 or "") or not (mtime or "").isdigit():
            raise ValueError("Invalid Zotero WebDAV properties")
        return md5, int(mtime)

    def download(self, key, filename):
        before = self.prop(key)
        r = self.dav(key + ".zip")
        if r.status_code == 404:
            raise Deferred("Waiting for source attachment ZIP")
        if len(r.content) > self.cfg["max_zip_bytes"]:
            raise ValueError("Source archive exceeds limit")
        try:
            data = pdf_from_zip(r.content, filename, self.cfg["max_zip_expanded_bytes"])
        except MissingPDF as exc:
            raise Deferred("Waiting for renamed attachment upload") from exc
        if len(data) > self.cfg["max_pdf_bytes"]:
            raise ValueError("PDF exceeds configured limit")
        validate_pdf(data)
        if hashlib.md5(data).hexdigest() != before[0] or self.prop(key) != before:
            raise Deferred("Source upload still changing")
        return data, before[0]

    def trash_output(self, key, marker):
        existing = self.item(key)
        if not existing or existing.get("deleted"):
            return False
        if marker not in [t["tag"] for t in existing.get("tags", [])]:
            raise Conflict("Output provenance conflict")
        version = existing.get("version")
        if not isinstance(version, int) or version < 0:
            raise Conflict("Output version is missing")
        response = self.api("/items/" + key, "DELETE", headers={"If-Unmodified-Since-Version": str(version)})
        if response.status_code not in (204, 404):
            raise Conflict("Zotero did not confirm output trash")
        check = self.item(key)
        if check and not check.get("deleted"):
            raise Conflict("Zotero output trash readback mismatch")
        return True

    def publish(self, key, parent, title, filename, data, marker, mtime, collections=None):
        expected = {"itemType": "attachment", "linkMode": "imported_file",
                    "title": title, "contentType": "application/pdf", "filename": filename,
                    "tags": [{"tag": marker}]}
        if parent:
            expected["parentItem"] = parent
        else:
            expected["collections"] = collections or []
        existing = self.item(key)
        if existing and existing.get("deleted"):
            raise Conflict("Output was trashed by user")
        if existing and ((existing.get("parentItem") or None) != parent or
                         any(existing.get(k) != v for k, v in expected.items() if k != "tags")):
            raise Conflict("Output item identity conflict")
        if existing and marker not in [t["tag"] for t in existing.get("tags", [])]:
            raise Conflict("Output provenance conflict")
        md5 = hashlib.md5(data).hexdigest()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(filename, data)
        blob = buf.getvalue()
        # Immutable output key: reuse a verified existing ZIP, never overwrite a different object.
        current = self.dav(key + ".zip")
        if current.status_code == 200:
            got = pdf_from_zip(current.content, filename, self.cfg["max_zip_expanded_bytes"])
            if digest(got) != digest(data):
                raise Conflict("Cloud output bytes conflict")
        else:
            put = self.dav(key + ".zip", "PUT", content=blob, headers={"If-None-Match": "*"})
            if put.status_code == 412:
                raise Deferred("Output already appeared; reconcile on next pass")
        # Full content readback precedes metadata visibility.
        got = self.dav(key + ".zip")
        if got.status_code != 200 or digest(pdf_from_zip(got.content, filename, self.cfg["max_zip_expanded_bytes"])) != digest(data):
            raise Conflict("Cloud output readback mismatch")
        prop = ('<properties version="1"><mtime>' + str(mtime) + '</mtime><hash>' + md5 + '</hash></properties>').encode()
        old_prop = self.dav(key + ".prop")
        if old_prop.status_code == 200:
            root = ET.fromstring(old_prop.content)
            if root.findtext("hash") != md5 or root.findtext("mtime") != str(mtime):
                raise Conflict("Cloud output metadata conflict")
        else:
            r = self.dav(key + ".prop", "PUT", content=prop,
                         headers={"If-None-Match": "*", "Content-Type": "text/xml"})
            if r.status_code == 412:
                raise Deferred("Output metadata appeared; reconcile on next pass")
        if self.prop(key) != (md5, mtime):
            raise Conflict("Cloud output property readback mismatch")
        if not existing:
            r = self.api("/items", "POST", json=[dict(expected, key=key, version=0)],
                         headers={"Zotero-Write-Token": digest((key + marker).encode())[:32]})
            if r.status_code == 412:
                raise Deferred("Metadata write outcome needs reconciliation")
            result = r.json()
            if result.get("failed"):
                raise Conflict("Zotero rejected output metadata: " + str(result["failed"]))
        check = self.item(key)
        if not check or (check.get("parentItem") or None) != parent or marker not in [t["tag"] for t in check.get("tags", [])]:
            raise Conflict("Zotero attachment readback mismatch")
