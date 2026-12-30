"""Authenticated source archive selection and deployment provenance binding."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parents[2]
REQUIRED_DOCUMENTS = ("BUILD.md", "SOURCE_OFFER.md", "pyproject.toml", "uv.lock")
FORBIDDEN_PARTS = {
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".venv",
    "node_modules", "cache", "caches", "queue", "queues", "papers", "state",
    "secrets", "backups", "build", "dist", "regression-50", "babeldoc-assets",
}
FORBIDDEN_SUFFIXES = {".pdf", ".sqlite", ".sqlite3", ".db", ".onnx", ".pyc", ".pyo",
                      ".key", ".pem", ".p12", ".pfx", ".log", ".zip", ".whl"}
FORBIDDEN_NAMES = {"queue.sqlite3", "jobs.sqlite3", "library.json", ".env", "credentials.json"}
ALLOWED_SOURCE_SUFFIXES = {".py", ".rs", ".js", ".mjs", ".cjs", ".json", ".jsonl", ".toml", ".lock",
                           ".md", ".txt", ".tsv", ".sh", ".container", ".volume", ".network", ".timer",
                           ".service", ".yaml", ".yml", ".ttf", ".otf", ".woff2", ".patch",
                           ".diff", ".cfg", ".ini", ".css", ".xhtml", ".xul", ".c", ".h", ".cpp",
                           ".hpp", ".cc", ".cu", ".proto", ".sql", ".html", ".jinja", ".j2"}
LICENSE_NAMES = {"LICENSE", "LICENCE", "COPYING", "COPYRIGHT", "NOTICE", "AUTHORS"}


class SourceOfferError(ValueError):
    pass


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                            text=True, check=False)
    if result.returncode:
        raise SourceOfferError(f"Cannot read source provenance: {' '.join(args)}")
    return result.stdout.strip()


def _deployment_manifest(root: Path) -> dict:
    images_path = root / "deploy" / "quadlet" / "images.json"
    if not images_path.is_file():
        return {"images": {}}
    value = json.loads(images_path.read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {"images": {}}


def _selected_files(root: Path) -> list[Path]:
    selected: list[Path] = []
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(name for name in dirs if name not in FORBIDDEN_PARTS)
        for name in sorted(files):
            path = Path(directory) / name
            relative = path.relative_to(root)
            if name in FORBIDDEN_NAMES or path.suffix.lower() in FORBIDDEN_SUFFIXES:
                continue
            if any(part in FORBIDDEN_PARTS for part in relative.parts):
                continue
            if name.startswith(".env") or name.endswith((".tmp", ".part", ".ready")):
                continue
            if relative.parts[0] in {"src", "vendor", "deploy", "domains", "tm", "assets", "tools", "tests"}:
                is_license = any(name.upper().startswith(tuple(license_name)) for license_name in LICENSE_NAMES)
                if path.suffix.lower() not in ALLOWED_SOURCE_SUFFIXES and not is_license:
                    continue
            if path.is_symlink() or not path.is_file():
                continue
            selected.append(path)
    return selected


def _credential_scan(path: Path, root: Path) -> None:
    # Test fixtures deliberately contain non-functional credentials.
    if "tests" in path.relative_to(root).parts:
        return
    # Reject private-key material and common credential assignments in text files.
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return
    if re.search(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----\s*\n[A-Za-z0-9+/=]{40,}", text):
        raise SourceOfferError(f"Private key in source selection: {path.relative_to(root)}")
    if path.name.endswith((".json", ".toml", ".yaml", ".yml", ".py", ".sh", ".service", ".container")):
        if re.search(r"(?i)(api[_-]?key|password|backend[_-]?token|secret)\s*[:=]\s*['\"][^'\"]{12,}['\"]", text):
            raise SourceOfferError(f"Possible credential in source selection: {path.relative_to(root)}")


def build_source_offer(output: Path, *, root: Path = REPO_ROOT) -> dict:
    """Build a deterministic authenticated source tarball and return its manifest."""
    root = Path(root).resolve()
    output = Path(output)
    if not root.is_dir():
        raise SourceOfferError("Source root is missing")
    for name in REQUIRED_DOCUMENTS:
        if not (root / name).is_file():
            raise SourceOfferError(f"Required source-offer document missing: {name}")
    commit = _git(root, "rev-parse", "HEAD")
    deployment = _deployment_manifest(root)
    built_at = datetime.now(timezone.utc).isoformat()
    files = _selected_files(root)
    selected: list[tuple[Path, bytes]] = []
    records: list[dict] = []
    for path in files:
        _credential_scan(path, root)
        data = path.read_bytes()
        selected.append((path, data))
        records.append({
            "path": path.relative_to(root).as_posix(),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    manifest = {
        "schema_version": "1.0",
        "archive": "paper-auto-v5-source.tar.gz",
        "commit": commit,
        "image_digests": deployment.get("images", deployment),
        "built_at": built_at,
        "contact": os.environ.get("PAPER_AUTO_SOURCE_CONTACT", "https://github.com/superjackche/paper-autotranslate"),
        "files": records,
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".source-offer-", dir=output.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with tarfile.open(temporary, "w:gz") as archive:
            import io

            for path, data in selected:
                info = tarfile.TarInfo(f"paper-auto-v5/{path.relative_to(root).as_posix()}")
                info.size = len(data)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(data))
            info = tarfile.TarInfo("paper-auto-v5/source-offer-manifest.json")
            info.size = len(manifest_bytes)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(manifest_bytes))
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, output)
        manifest["sha256"] = hashlib.sha256(output.read_bytes()).hexdigest()
        manifest["bytes"] = output.stat().st_size
        return manifest
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def verify_source_offer(archive_path: Path, manifest: dict) -> bool:
    archive_path = Path(archive_path)
    if hashlib.sha256(archive_path.read_bytes()).hexdigest() != manifest["sha256"]:
        raise SourceOfferError("Source archive SHA mismatch")
    with tarfile.open(archive_path, "r:gz") as archive:
        members = archive.getmembers()
        expected = {"paper-auto-v5/" + row["path"] for row in manifest["files"]}
        expected.add("paper-auto-v5/source-offer-manifest.json")
        if {member.name for member in members} != expected:
            raise SourceOfferError("Source archive selection mismatch")
        for member in members:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not member.isfile():
                raise SourceOfferError("Unsafe source archive member")
            data = archive.extractfile(member).read()
            record = next((row for row in manifest["files"] if row["path"] == member.name.removeprefix(
                "paper-auto-v5/")), None)
            if record and (len(data) != record["bytes"] or hashlib.sha256(data).hexdigest() != record["sha256"]):
                raise SourceOfferError(f"Source archive member mismatch: {member.name}")
    return True
