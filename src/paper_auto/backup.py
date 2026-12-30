"""Immutable, verified backup bundles with guarded retention and offsite SFTP."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable

from .ir import atomic_write_bytes

TAG = re.compile(r"^\d{8}T\d{6}Z(?:-[A-Za-z0-9][A-Za-z0-9._-]*)?$")


class BackupError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _run_postgres(command: list[str], destination: Path, runner: Callable,
                  socket_dir: str | None = None) -> None:
    """Dump through the trusted local PostgreSQL socket shared at /backup.

    The postgres container exports ``unix_socket_directories=/backup/socket``;
    the backup container mounts only /backup and invokes the client directly as
    UID postgres. No database password or Podman socket is used.
    """
    temporary = destination.with_name(destination.name + ".part")
    socket_dir = socket_dir or "/backup/socket"
    if command[0] == "pg_dump":
        command = ["pg_dump", "-h", socket_dir, "-U", "postgres", "-Fc",
                   "-f", str(temporary), command[-1]]
    else:
        command = ["pg_dumpall", "-h", socket_dir, "-U", "postgres", "--globals-only"]
    result = runner(command, stdout=temporary.open("wb") if command[0] == "pg_dumpall" else subprocess.DEVNULL,
                    stderr=subprocess.PIPE, check=False)
    if result.returncode:
        temporary.unlink(missing_ok=True)
        raise BackupError(f"PostgreSQL dump failed with exit {result.returncode}")
    if not temporary.is_file() or temporary.stat().st_size == 0:
        temporary.unlink(missing_ok=True)
        raise BackupError("PostgreSQL dump is empty")
    os.chmod(temporary, 0o600)
    os.replace(temporary, destination)
    _fsync_directory(destination.parent)


def _valid_relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or ".." in path.parts or "\\" in value or ":" in value:
        raise BackupError(f"Unsafe backup path: {value!r}")
    return path


def _record(path: Path, root: Path) -> dict:
    relative = path.relative_to(root).as_posix()
    _valid_relative(relative)
    return {"path": relative, "bytes": path.stat().st_size, "sha256": sha256_file(path)}


def _legacy_job(job) -> bool:
    manifest = job.manifest if isinstance(job.manifest, dict) else {}
    return (job.engine == "legacy"
            and manifest.get("artifact_root") == "jobs"
            and manifest.get("v4_job_id") == job.id)


def _artifact_relative(job, path: Path, state_dir: Path | None) -> str:
    if _legacy_job(job):
        return (PurePosixPath("state/jobs") / job.id / path.relative_to(job.run_dir)).as_posix()
    if state_dir is not None and path.is_relative_to(state_dir):
        return path.relative_to(state_dir).as_posix()
    return path.name


def _artifact_candidates(session_factory=None) -> tuple[list[Path], list[Path]]:
    candidates: list[Path] = []
    excluded: list[Path] = []
    if session_factory is None:
        return candidates, excluded
    from .models import Job
    from .queue import read_receipt

    with session_factory() as session:
        jobs = session.query(Job).all()
        for job in jobs:
            if not job.run_dir:
                continue
            root = Path(job.run_dir)
            if not root.is_dir():
                continue
            if _legacy_job(job):
                # Migrated V4 history has no V5 attempt receipt. Its terminal
                # states are complete read-only history, not in-progress work.
                files = [path for path in root.rglob("*") if path.is_file()]
                if job.state in {"translated", "failed"}:
                    candidates.extend(files)
                else:
                    excluded.extend(files)
                continue
            receipt = read_receipt(root, job.id, job.attempts) if job.attempts else None
            if job.state == "running" or receipt is None or receipt["status"] != "succeeded":
                excluded.append(root / "source.pdf")
                excluded.extend(path for path in root.rglob("*") if path.is_file() and path.name != "source.pdf")
                continue
            for stage in ("intake", "ocr", "translate", "render", "qa"):
                checkpoint = root / "checkpoints" / f"{stage}.json"
                if checkpoint.is_file():
                    candidates.append(checkpoint)
            for relative in ("source.pdf", "manifest.json", "ocr.json", "segments.jsonl",
                             "translations.jsonl", "glossary.json", "layout-plan.json",
                             "qa-report.json", "native-ir/layout_plan.json",
                             "native-ir/layout_detection.json", "native-ir/source_locations.json",
                             "native-ir/preservation_report.json",
                             "native-ir/upstream-segments.jsonl",
                             "native-ir/upstream-translations.jsonl",
                             "paperlocale/run_manifest.json",
                             "paperlocale/layout_plan.json",
                             "paperlocale/layout_detection.json",
                             "paperlocale/source_locations.json",
                             "paperlocale/preservation_report.json",
                             "paperlocale/repair_context.json",
                             "paperlocale/segments.jsonl",
                             "paperlocale/translations.jsonl",
                             "prepared.pdf",
                             "render_output/translated.pdf", "outputs/zh.pdf",
                             "outputs/bilingual.pdf", "receipts/result-%d.json" % job.attempts):
                path = root / relative
                if path.is_file():
                    candidates.append(path)
            model_events = root / "model-events"
            if model_events.is_dir():
                candidates.extend(path for path in model_events.glob("*.json") if path.is_file())
    return candidates, excluded


def create_bundle(
    backup_root: Path,
    tag: str,
    *,
    session_factory=None,
    state_dir: Path | None = None,
    command_runner: Callable | None = None,
    require_quiesced: bool = False,
    started_at: datetime | None = None,
    socket_dir: str | None = None,
) -> dict:
    """Create one immutable bundle; interrupted staging never looks complete.

    ``pg_dump`` and ``pg_dumpall`` are executed through the postgres Unix socket.
    Each command fsyncs a ``.part`` file and atomically publishes the final dump.
    Bundle artifacts are hashed before and after copying; changing files are excluded.
    """
    if not TAG.fullmatch(tag):
        raise BackupError("Invalid backup tag")
    root = Path(backup_root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    final = root / tag
    if final.exists():
        raise BackupError("Backup tag already exists")
    staging = Path(tempfile.mkdtemp(prefix=f".{tag}.", dir=root))
    os.chmod(staging, 0o700)
    runner = command_runner or subprocess.run
    excluded: list[str] = []
    quiesced = False
    try:
        if session_factory is not None:
            from sqlalchemy import func, select

            from .models import Job
            with session_factory() as session:
                running = session.scalar(select(func.count()).select_from(Job).where(Job.state == "running"))
                quiesced = running == 0
                if require_quiesced and not quiesced:
                    raise BackupError("Backup requires a quiesced queue")
        _run_postgres(["pg_dump", "-U", "postgres", "-Fc", "paper_auto"],
                      staging / "database.dump", runner, socket_dir)
        _run_postgres(["pg_dumpall", "--globals-only", "-U", "postgres"],
                      staging / "globals.sql", runner, socket_dir)
        artifact_root = staging / "artifacts"
        artifact_root.mkdir(mode=0o700)
        candidates, excluded_paths = _artifact_candidates(session_factory)
        legacy_destinations: dict[Path, str] = {}
        if session_factory is not None:
            from .models import Job
            with session_factory() as session:
                for job in session.query(Job).all():
                    if _legacy_job(job) and job.run_dir:
                        for source in Path(job.run_dir).rglob("*"):
                            if source.is_file():
                                legacy_destinations[source] = _artifact_relative(job, source, state_dir)
        excluded.extend(legacy_destinations.get(path, path.relative_to(Path(state_dir)).as_posix()
                         if path.is_relative_to(Path(state_dir)) else path.name)
                        for path in excluded_paths)
        excluded_sources = set(excluded_paths)
        candidates = [path for path in candidates if path not in excluded_sources]
        if state_dir is not None:
            tm = Path(state_dir) / "tm"
            if tm.is_dir():
                candidates.extend(path for path in tm.glob("*.json") if path.is_file())
        for source in sorted(set(candidates)):
            try:
                relative = (legacy_destinations[source] if state_dir is not None
                            and source in legacy_destinations else
                            f"state/{source.relative_to(state_dir).as_posix()}"
                            if state_dir is not None and source.is_relative_to(state_dir) else source.name)
                _valid_relative(relative)
                before = _record(source, source.parent)
                destination = artifact_root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
                after = _record(source, source.parent)
                if before != after or before["sha256"] != sha256_file(destination):
                    destination.unlink(missing_ok=True)
                    excluded.append(relative)
                    continue
                _fsync_directory(destination.parent)
            except (OSError, ValueError):
                excluded.append(relative)
        manifest = {
            "schema_version": "1.0",
            "tag": tag,
            "created_at": (started_at or datetime.now(timezone.utc)).isoformat(),
            "quiesced": quiesced,
            "excluded_in_progress": sorted(excluded),
            "files": [_record(path, staging) for path in sorted(staging.rglob("*"))
                      if path.is_file()],
        }
        atomic_write_bytes(staging / "manifest.json",
                           (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode())
        receipt = {
            "schema_version": "1.0", "tag": tag, "status": "complete", "quiesced": quiesced,
            "files": len(manifest["files"]), "completed_at": datetime.now(timezone.utc).isoformat(),
        }
        atomic_write_bytes(staging / "receipt.json",
                           (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode())
        _verify_bundle(staging)
        if final.exists():
            raise BackupError("Backup tag appeared during creation")
        os.rename(staging, final)
        _fsync_directory(root)
        return manifest
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _verify_bundle(bundle: Path) -> None:
    manifest = json.loads((bundle / "manifest.json").read_text())
    required = {"database.dump", "globals.sql"}
    listed = {row["path"] for row in manifest["files"]}
    if not required <= listed or any(not path.startswith("artifacts/") for path in listed - required):
        raise BackupError("Backup manifest file set is invalid")
    for row in manifest["files"]:
        path = bundle.joinpath(*_valid_relative(row["path"]).parts)
        if not path.resolve().is_relative_to(bundle.resolve()) or not path.is_file():
            raise BackupError("Backup artifact is missing")
        if path.stat().st_size != row["bytes"] or sha256_file(path) != row["sha256"]:
            raise BackupError(f"Backup artifact hash mismatch: {row['path']}")
    receipt = json.loads((bundle / "receipt.json").read_text())
    if receipt.get("status") != "complete":
        raise BackupError("Backup receipt is incomplete")


def rclone_copy(bundle: Path, remote: str, *, runner: Callable | None = None,
                verify_root: Path | None = None) -> dict:
    runner = runner or subprocess.run
    destination = remote.rstrip("/") + "/" + bundle.name
    result = runner(["rclone", "copy", str(bundle), destination, "--immutable", "--checksum"],
                    capture_output=True, text=True, check=False)
    if result.returncode:
        raise BackupError("rclone upload failed")
    verify = Path(verify_root or Path(tempfile.mkdtemp(prefix="backup-verify-"))) / bundle.name
    if verify.exists():
        raise BackupError("Verification destination already exists")
    verify.parent.mkdir(parents=True, exist_ok=True)
    result = runner(["rclone", "copy", destination, str(verify), "--immutable", "--checksum"],
                    capture_output=True, text=True, check=False)
    if result.returncode:
        raise BackupError("rclone download verification failed")
    try:
        _verify_bundle(verify)
        for path in bundle.rglob("*"):
            if path.is_file():
                downloaded = verify / path.relative_to(bundle)
                if sha256_file(path) != sha256_file(downloaded):
                    raise BackupError(f"Remote file mismatch: {path.name}")
    finally:
        if verify_root is None:
            shutil.rmtree(verify.parent, ignore_errors=True)
    return {"status": "verified", "remote": destination, "tag": bundle.name}


class _SFTPError(BackupError):
    pass


def _quote_sftp_path(value: str) -> str:
    path = PurePosixPath(value)
    if not path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise BackupError("Unsafe offsite SFTP path")
    return '"' + path.as_posix().replace("\\", "\\\\").replace('"', '\\"') + '"'


class _OpenSSHSFTP:
    """OpenSSH batch SFTP client with strict host and identity verification."""

    def __init__(self, remote: str, *, ssh_executable: str = "ssh",
                 key_file: Path | None = None, known_hosts: Path | None = None,
                 runner: Callable | None = None):
        try:
            user_host, path = remote.split("/", 1)
        except ValueError as error:
            raise BackupError("Offsite remote must be user@host:/absolute/path") from error
        if not re.fullmatch(r"[A-Za-z0-9._-]+@[A-Za-z0-9._-]+", user_host):
            raise BackupError("Invalid offsite SFTP remote")
        self.remote_path = "/" + path.lstrip("/")
        _quote_sftp_path(self.remote_path)
        if known_hosts is None:
            raise BackupError("Strict known_hosts file is required")
        self.command = [ssh_executable, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                        "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=15",
                        "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                        "-o", "KexAlgorithms=+mlkem768x25519-sha256",
                        "-o", f"UserKnownHostsFile={known_hosts}"]
        if key_file is not None:
            self.command.extend(["-i", str(key_file)])
        sftp_executable = str(Path(ssh_executable).with_name("sftp"))
        if not Path(sftp_executable).is_file():
            raise BackupError("OpenSSH SFTP client is missing")
        self.command = [sftp_executable, "-S", ssh_executable, *self.command[1:]]
        self.command.extend(["-b", "-", user_host])
        self.runner = runner or subprocess.run

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def _run(self, *commands: str) -> str:
        result = self.runner(self.command, input="\n".join(commands) + "\n",
                             capture_output=True, text=True, check=False)
        if result.returncode:
            raise _SFTPError("Offsite SFTP batch operation failed")
        return result.stdout

    def mkdirs(self, remote_directory: str) -> None:
        current = PurePosixPath("/")
        for part in PurePosixPath(remote_directory).parts[1:]:
            current /= part
            result = self.runner(self.command, input=f"-mkdir {_quote_sftp_path(current.as_posix())}\n",
                                 capture_output=True, text=True, check=False)
            if result.returncode:
                self._run(f"ls {_quote_sftp_path(current.as_posix())}")

    def put(self, local: Path, remote: str) -> None:
        self.mkdirs(PurePosixPath(remote).parent.as_posix())
        self._run(f"put {_quote_sftp_path(str(local))} {_quote_sftp_path(remote)}")

    def listdir(self, remote: str) -> list[tuple[str, bool, int]]:
        output = self._run(f"ls -l {_quote_sftp_path(remote)}")
        result = []
        for line in output.splitlines():
            parts = line.split(None, 8)
            if len(parts) != 9:
                continue
            permissions = parts[0]
            if not permissions.startswith(("-", "d")):
                continue
            name = parts[8]
            if " -> " in name:
                name = name.split(" -> ", 1)[0]
            name = PurePosixPath(name).name
            try:
                size = int(parts[4])
            except ValueError:
                size = 0
            result.append((name, permissions.startswith("d"), size))
        return result

    def get(self, remote: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        self._run(f"get {_quote_sftp_path(remote)} {_quote_sftp_path(str(local))}")

    def stat(self, remote: str) -> int:
        entries = self.listdir(PurePosixPath(remote).parent.as_posix())
        return next(size for name, _, size in entries if name == PurePosixPath(remote).name)

    def delete(self, remote: str) -> None:
        self._run(f"rm {_quote_sftp_path(remote)}")


def parse_offsite_remote(remote: str) -> tuple[str, str, str]:
    match = re.fullmatch(r"sftp://([A-Za-z0-9._-]+)@([A-Za-z0-9._-]+)(/[^\s]+)?", remote)
    if match is None:
        raise BackupError("Invalid offsite SFTP remote")
    return match.group(1) + "@" + match.group(2), match.group(3) or "/", match.group(2)


def _offsite_settings() -> tuple[str, Path, Path]:
    return (os.environ.get("PAPER_AUTO_OFFSITE_SSH",
                           os.environ.get("PAPER_AUTO_SSH_BIN", "ssh")),
            Path(os.environ.get("PAPER_AUTO_OFFSITE_KEY_FILE", "/secrets/offsite.key")),
            Path(os.environ.get("PAPER_AUTO_OFFSITE_KNOWN_HOSTS", "/secrets/offsite.known_hosts")))


def sftp_put_file(client: _OpenSSHSFTP, local: Path, remote: str) -> None:
    client.put(local, remote)


def sftp_download_verified(client: _OpenSSHSFTP, remote: str, bundle: Path,
                           verify_root: Path) -> Path:
    verify = Path(verify_root) / bundle.name
    if verify.exists():
        raise BackupError("Verification destination already exists")
    verify.mkdir(parents=True, mode=0o700)
    for path in sorted(bundle.rglob("*")):
        if path.is_file():
            relative = path.relative_to(bundle).as_posix()
            downloaded = verify / relative
            client.get(remote.rstrip("/") + "/" + relative, downloaded)
            if sha256_file(path) != sha256_file(downloaded):
                raise BackupError(f"Remote file mismatch: {path.name}")
    _verify_bundle(verify)
    return verify


def offsite_copy(bundle: Path, remote: str, *, verify_root: Path | None = None,
                 ssh_executable: str | None = None, key_file: Path | None = None,
                 known_hosts: Path | None = None) -> dict:
    default_ssh, default_key, default_hosts = _offsite_settings()
    user_host, remote_root, _ = parse_offsite_remote(remote)
    with _OpenSSHSFTP(user_host + remote_root, ssh_executable=ssh_executable or default_ssh,
                      key_file=key_file or default_key,
                      known_hosts=known_hosts or default_hosts) as client:
        for source in sorted(bundle.rglob("*")):
            if not source.is_file():
                continue
            relative = source.relative_to(bundle).as_posix()
            _valid_relative(relative)
            destination = remote_root.rstrip("/") + "/" + bundle.name + "/" + relative
            sftp_put_file(client, source, destination)
            if client.stat(destination) != source.stat().st_size:
                raise BackupError(f"Remote size mismatch: {relative}")
        temporary = Path(tempfile.mkdtemp(prefix="paper-auto-offsite-verify-")) if verify_root is None else Path(verify_root)
        try:
            sftp_download_verified(client, remote_root.rstrip("/") + "/" + bundle.name,
                                   bundle, temporary)
        finally:
            if verify_root is None:
                shutil.rmtree(temporary, ignore_errors=True)
    return {"status": "verified", "remote": remote.rstrip("/") + "/" + bundle.name,
            "tag": bundle.name, "transport": "host-openssh-sftp-batch"}


def offsite_manifests(remote: str, *, ssh_executable: str | None = None,
                      key_file: Path | None = None, known_hosts: Path | None = None) -> list[dict]:
    default_ssh, default_key, default_hosts = _offsite_settings()
    user_host, remote_root, _ = parse_offsite_remote(remote)
    manifests = []
    with tempfile.TemporaryDirectory(prefix="paper-auto-offsite-inventory-") as directory:
        root = Path(directory)
        with _OpenSSHSFTP(user_host + remote_root, ssh_executable=ssh_executable or default_ssh,
                          key_file=key_file or default_key,
                          known_hosts=known_hosts or default_hosts) as client:
            for name, is_directory, _ in client.listdir(remote_root):
                if not is_directory or not TAG.fullmatch(name):
                    continue
                prefix = remote_root.rstrip("/") + "/" + name
                try:
                    client.get(prefix + "/manifest.json", root / "manifest.json")
                    client.get(prefix + "/receipt.json", root / "receipt.json")
                    value = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
                    receipt = json.loads((root / "receipt.json").read_text(encoding="utf-8"))
                except (ValueError, OSError, _SFTPError) as error:
                    raise BackupError("Remote backup metadata is unreadable") from error
                if value.get("tag") != name or receipt.get("tag") != name:
                    raise BackupError("Remote backup tag mismatch")
                manifests.append({"path": f"paper-auto-v5-backup/{name}",
                                  "status": "complete" if receipt.get("status") == "complete" else "incomplete",
                                  "created_at": value.get("created_at", "")})
    return sorted(manifests, key=lambda row: row["created_at"])


def offsite_download_bundle(remote: str, tag: str, destination: Path, *,
                            ssh_executable: str | None = None, key_file: Path | None = None,
                            known_hosts: Path | None = None) -> Path:
    if not TAG.fullmatch(tag):
        raise BackupError("Retention tag invalid")
    default_ssh, default_key, default_hosts = _offsite_settings()
    user_host, remote_root, _ = parse_offsite_remote(remote)
    downloaded = Path(destination) / tag
    with _OpenSSHSFTP(user_host + remote_root, ssh_executable=ssh_executable or default_ssh,
                      key_file=key_file or default_key,
                      known_hosts=known_hosts or default_hosts) as client:
        prefix = remote_root.rstrip("/") + "/" + tag

        def download_directory(remote_directory: str, local_directory: Path) -> None:
            local_directory.mkdir(parents=True, exist_ok=True)
            for name, is_directory, _ in client.listdir(remote_directory):
                _valid_relative(name)
                if is_directory:
                    download_directory(remote_directory + "/" + name, local_directory / name)
                else:
                    client.get(remote_directory + "/" + name, local_directory / name)

        download_directory(prefix, downloaded)
        _verify_bundle(downloaded)
    return downloaded


def offsite_delete_bundle(remote: str, tag: str, *, ssh_executable: str | None = None,
                          key_file: Path | None = None, known_hosts: Path | None = None) -> None:
    if not TAG.fullmatch(tag):
        raise BackupError("Retention tag invalid")
    default_ssh, default_key, default_hosts = _offsite_settings()
    user_host, remote_root, _ = parse_offsite_remote(remote)
    with _OpenSSHSFTP(user_host + remote_root, ssh_executable=ssh_executable or default_ssh,
                      key_file=key_file or default_key,
                      known_hosts=known_hosts or default_hosts) as client:
        prefix = remote_root.rstrip("/") + "/" + tag
        for directory, is_directory, _ in client.listdir(prefix):
            names = client.listdir(prefix + "/" + directory) if is_directory else []
            for child, _, _ in names:
                client.delete(prefix + "/" + directory + "/" + child)
            if not is_directory:
                client.delete(prefix + "/" + directory)


def select_expired(bundles: list[dict], *, daily: int = 30, weekly: int = 12,
                   monthly: int = 12, now: datetime | None = None) -> list[str]:
    """Select explicit manifest paths only; latest complete bundle is always kept."""
    now = now or datetime.now(timezone.utc)
    valid = sorted((row for row in bundles if row.get("status") == "complete"),
                   key=lambda row: row["created_at"], reverse=True)
    if not valid:
        return []
    keep: set[str] = {valid[0]["path"]}
    periods: list[set[str]] = []
    for unit, limit in (("daily", daily), ("weekly", weekly), ("monthly", monthly)):
        selected: set[str] = set()
        seen: set[str] = set()
        for row in valid:
            when = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
            if unit == "weekly":
                period = when.isocalendar()[:2]
            elif unit == "monthly":
                period = (when.year, when.month)
            else:
                period = when.date().isoformat()
            if period in seen:
                continue
            seen.add(period)
            selected.add(row["path"])
            if len(selected) >= limit:
                break
        periods.append(selected)
        keep.update(selected)
    return sorted(row["path"] for row in valid if row["path"] not in keep)


def prune_remote(
    manifests: list[dict],
    *,
    delete: Callable[[str], bool],
    restore_sample: Callable[[], bool],
    now: datetime | None = None,
) -> dict:
    """Delete only manifest-listed expired objects after a fresh restore sample."""
    if not restore_sample():
        raise BackupError("Restore sample failed; refusing retention deletion")
    expired = select_expired(manifests, now=now)
    deleted: list[str] = []
    for path in expired:
        if any(path == retained for row in manifests[:1] for retained in row.get("retained_paths", [])):
            raise BackupError("Refusing to delete a retained or sole complete copy")
        if not path.startswith("paper-auto-v5-backup/") or ".." in PurePosixPath(path).parts:
            raise BackupError("Retention path is outside the backup prefix")
        if not delete(path):
            raise BackupError(f"Remote delete failed: {path}")
        deleted.append(path)
    return {"status": "pruned", "deleted": deleted, "expired": expired}
