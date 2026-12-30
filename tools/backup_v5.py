#!/usr/bin/env python3
"""Create, verify and explicitly retain Paper AutoTranslate V5 backups."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from paper_auto.backup import (  # noqa: E402
    TAG,
    BackupError,
    _verify_bundle,
    create_bundle,
    offsite_copy,
    offsite_delete_bundle,
    offsite_download_bundle,
    offsite_manifests,
    prune_remote,
    rclone_copy,
)


def utc_tag() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def validate_remote(remote: str) -> str:
    remote = remote.rstrip("/")
    if not remote or any(char.isspace() for char in remote) or "?" in remote or "#" in remote:
        raise BackupError("Invalid backup destination")
    if remote.startswith("sftp://"):
        from paper_auto.backup import parse_offsite_remote
        parse_offsite_remote(remote)
    elif not remote.startswith("rclone:"):
        raise BackupError("Remote must use sftp:// or an rclone: backend")
    if not remote.endswith("/paper-auto-v5-backup"):
        raise BackupError("Remote must end in /paper-auto-v5-backup")
    return remote


def remote_manifests(remote: str, runner) -> list[dict]:
    """Inventory only direct bundle manifests, never recursive-delete a directory."""
    listed = runner(["rclone", "lsf", remote, "--recursive", "--files-only"],
                    capture_output=True, text=True, check=False)
    if listed.returncode:
        raise BackupError("Remote backup inventory failed")
    manifests = []
    with tempfile.TemporaryDirectory(prefix="paper-auto-inventory-") as directory:
        root = Path(directory)
        for line in listed.stdout.splitlines():
            parts = Path(line).parts
            if len(parts) != 2 or parts[1] != "manifest.json":
                continue
            tag = parts[0]
            if not TAG.fullmatch(tag):
                continue
            target = root / tag
            target.mkdir()
            for name in ("manifest.json", "receipt.json"):
                result = runner(["rclone", "copyto", f"{remote}/{tag}/{name}",
                                 str(target / name), "--immutable", "--checksum"],
                                capture_output=True, text=True, check=False)
                if result.returncode:
                    raise BackupError("Remote backup metadata download failed")
            try:
                value = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
                receipt = json.loads((target / "receipt.json").read_text(encoding="utf-8"))
            except (ValueError, OSError) as error:
                raise BackupError("Remote backup metadata is unreadable") from error
            if value.get("tag") != tag or receipt.get("tag") != tag:
                raise BackupError("Remote backup tag mismatch")
            status = "complete" if receipt.get("status") == "complete" else "incomplete"
            manifests.append({"path": f"paper-auto-v5-backup/{tag}",
                              "status": status,
                              "created_at": value.get("created_at", "")})
    return sorted(manifests, key=lambda row: row["created_at"])


def retention_plan(manifests: list[dict]) -> dict:
    from paper_auto.backup import select_expired

    complete = sorted((row for row in manifests if row.get("status") == "complete"),
                      key=lambda row: row["created_at"], reverse=True)
    if not complete:
        raise BackupError("No complete remote backup available for retention")
    expired = select_expired(complete)
    return {"latest": complete[0]["path"], "expired": expired,
            "delete": [f"paper-auto-v5-backup/{Path(path).name}" for path in expired]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-root", type=Path,
                        default=Path.home() / ".local/state/paper-auto-v5/backup")
    parser.add_argument("--state-dir", type=Path,
                        default=Path.home() / ".local/state/paper-auto-v5")
    parser.add_argument("--database-url", default=None,
                        help="Optional deployment URL; the unit defaults to the local /backup socket")
    parser.add_argument("--postgres-socket-dir", default=None,
                        help="PostgreSQL Unix socket directory; defaults to /backup/socket")
    parser.add_argument("--tag", default=None)
    parser.add_argument("--remote", default=None)
    parser.add_argument("--prune", action="store_true", help="Explicitly delete expired remote bundles")
    parser.add_argument("--require-quiesced", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Validate arguments without writing or deleting")
    options = parser.parse_args(argv)
    if options.prune and not options.remote:
        parser.error("--prune requires --remote")
    tag = options.tag or utc_tag()
    if not TAG.fullmatch(tag):
        parser.error("--tag must be YYYYMMDDTHHMMSSZ with an optional safe suffix")
    remote = validate_remote(options.remote) if options.remote else None
    if options.dry_run:
        print(json.dumps({"status": "dry_run", "tag": tag, "backup_root": str(options.backup_root),
                          "state_dir": str(options.state_dir), "remote": remote,
                          "prune": options.prune,
                          "require_quiesced": options.require_quiesced}))
        return 0

    from paper_auto.db import create_db_engine, create_session_factory

    database_url = options.database_url or (
        "postgresql+psycopg://paper-api@/paper_auto?host=" + (options.postgres_socket_dir or "/backup/socket"))
    engine = create_db_engine(database_url)
    try:
        factory = create_session_factory(engine)
        manifest = create_bundle(options.backup_root, tag, session_factory=factory,
                                 state_dir=options.state_dir,
                                 require_quiesced=options.require_quiesced,
                                 socket_dir=options.postgres_socket_dir)
    finally:
        engine.dispose()
    result = {"status": "verified", "tag": tag, "bundle": str(options.backup_root / tag),
              "quiesced": manifest["quiesced"], "files": len(manifest["files"])}
    if remote:
        if remote.startswith("sftp://"):
            result["remote_copy"] = offsite_copy(options.backup_root / tag, remote)
        else:
            result["remote_copy"] = rclone_copy(options.backup_root / tag, remote)
        if options.prune:
            if remote.startswith("sftp://"):
                inventory = offsite_manifests(remote)

                def restore_sample():
                    with tempfile.TemporaryDirectory(prefix="paper-auto-restore-") as directory:
                        offsite_download_bundle(remote, inventory[-1]["path"].rsplit("/", 1)[1],
                                                Path(directory))
                    return True

                def delete(path):
                    if not path.startswith("paper-auto-v5-backup/"):
                        raise BackupError("Retention path outside backup prefix")
                    offsite_delete_bundle(remote, path.removeprefix("paper-auto-v5-backup/"))
                    return True

                result["prune"] = prune_remote(inventory, delete=delete, restore_sample=restore_sample)
                print(json.dumps(result, sort_keys=True))
                return 0
            def runner(command, **kwargs):
                return subprocess.run(command, check=False, **kwargs)

            inventory = remote_manifests(remote, runner)
            if not inventory:
                raise BackupError("No remote manifests available for guarded retention")

            def restore_sample():
                latest = inventory[-1]
                tag = latest["path"].rsplit("/", 1)[1]
                with tempfile.TemporaryDirectory(prefix="paper-auto-restore-") as directory:
                    downloaded = Path(directory) / tag
                    result = runner(["rclone", "copy", f"{remote}/{tag}", str(downloaded),
                                     "--immutable", "--checksum"],
                                    capture_output=True, text=True, check=False)
                    if result.returncode:
                        raise BackupError("Fresh remote restore download failed")
                    _verify_bundle(downloaded)
                    return True

            def delete(path):
                if not path.startswith("paper-auto-v5-backup/"):
                    raise BackupError("Retention path outside backup prefix")
                relative = path.removeprefix("paper-auto-v5-backup/")
                if not TAG.fullmatch(relative):
                    raise BackupError("Retention tag invalid")
                # Delete only manifest-listed bundle artifacts, never a remote directory.
                listed_bundle = runner(["rclone", "lsf", f"{remote}/{relative}",
                                        "--recursive", "--files-only"],
                                       capture_output=True, text=True, check=False)
                if listed_bundle.returncode:
                    return False
                names = listed_bundle.stdout.splitlines()
                if any(not name or ".." in Path(name).parts for name in names):
                    return False
                for name in names:
                    deleted = runner(["rclone", "deletefile", f"{remote}/{relative}/{name}"],
                                     capture_output=True, text=True, check=False)
                    if deleted.returncode:
                        return False
                return True

            result["prune"] = prune_remote(inventory, delete=delete, restore_sample=restore_sample)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BackupError as error:
        print(f"backup failed: {error}", file=sys.stderr)
        raise SystemExit(1)
