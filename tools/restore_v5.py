#!/usr/bin/env python3
"""Verify and restore a Paper AutoTranslate V5 backup bundle into a target/scratch environment."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from paper_auto.backup import BackupError, _valid_relative, _verify_bundle, sha256_file  # noqa: E402


def restore_bundle(
    bundle_dir: Path,
    target_state_dir: Path,
    *,
    postgres_socket_dir: str | None = None,
    database_name: str = "paper_auto",
    postgres_user: str = "postgres",
    restore_db: bool = True,
    apply_globals: bool = False,
    force: bool = False,
    runner=subprocess.run,
) -> dict:
    """Verify bundle integrity, restore artifacts into target_state_dir, and optionally pg_restore."""
    bundle = Path(bundle_dir).resolve()
    _verify_bundle(bundle)
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    target = Path(target_state_dir).resolve()
    if target.exists() and any(target.iterdir()) and not force:
        raise BackupError(
            f"Target state directory is non-empty ({target}); pass --force to restore into it"
        )
    target.mkdir(mode=0o700, parents=True, exist_ok=True)

    restored_files = 0
    for row in manifest["files"]:
        rel = _valid_relative(row["path"])
        if rel.parts[0] != "artifacts":
            continue
        source = bundle / rel
        inner_parts = rel.parts[2:] if len(rel.parts) >= 3 and rel.parts[1] == "state" else rel.parts[1:]
        inner = Path(*inner_parts)
        destination = target / inner
        if not destination.resolve().is_relative_to(target):
            raise BackupError(f"Unsafe artifact destination: {inner}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        if sha256_file(destination) != row["sha256"]:
            raise BackupError(f"Restored artifact SHA mismatch: {inner}")
        restored_files += 1

    db_restored = False
    if restore_db:
        if not postgres_socket_dir:
            raise BackupError("--postgres-socket-dir is required unless --artifacts-only is set")
        if apply_globals:
            globals_path = bundle / "globals.sql"
            res = runner(
                ["psql", "-h", postgres_socket_dir, "-U", postgres_user, "-v", "ON_ERROR_STOP=1",
                 "-f", str(globals_path)],
                capture_output=True, text=True, check=False,
            )
            if res.returncode != 0:
                raise BackupError(f"psql globals restore failed: {res.stderr.strip()}")
        dump_path = bundle / "database.dump"
        res = runner(
            ["pg_restore", "-h", postgres_socket_dir, "-U", postgres_user,
             "--clean", "--if-exists", "--exit-on-error", "-d", database_name, str(dump_path)],
            capture_output=True, text=True, check=False,
        )
        if res.returncode != 0:
            raise BackupError(f"pg_restore failed: {res.stderr.strip()}")
        db_restored = True

    return {
        "status": "restored",
        "tag": manifest["tag"],
        "bundle": str(bundle),
        "target_state_dir": str(target),
        "restored_artifacts": restored_files,
        "database_restored": db_restored,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True, help="Path to a verified local backup bundle")
    parser.add_argument("--target-state-dir", type=Path, required=True, help="Target/scratch state directory")
    parser.add_argument("--postgres-socket-dir", default=None, help="PostgreSQL Unix socket directory")
    parser.add_argument("--database", default="paper_auto")
    parser.add_argument("--postgres-user", default="postgres")
    parser.add_argument("--apply-globals", action="store_true", help="Apply globals.sql before pg_restore")
    parser.add_argument("--artifacts-only", action="store_true", help="Verify bundle and restore files only")
    parser.add_argument("--force", action="store_true", help="Allow restoring into a non-empty target dir")
    args = parser.parse_args(argv)
    result = restore_bundle(
        args.bundle,
        args.target_state_dir,
        postgres_socket_dir=args.postgres_socket_dir,
        database_name=args.database,
        postgres_user=args.postgres_user,
        restore_db=not args.artifacts_only,
        apply_globals=args.apply_globals,
        force=args.force,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BackupError as error:
        print(f"restore failed: {error}", file=sys.stderr)
        raise SystemExit(1)
