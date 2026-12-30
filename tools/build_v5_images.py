#!/usr/bin/env python3
"""Build and verify the streamlined 3-image Paper AutoTranslate V5 container stack."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGES = ("app", "index", "ocr")
PYTHON_BASE = (
    "docker.io/library/python:3.12.16-trixie@"
    "sha256:83a456eee3a362444aafbd09ec5c2bfdd4cb4c1efcebcce709e393be86a782a8"
)
POSTGRES_BASE = (
    "docker.io/library/postgres@"
    "sha256:1eff563f6c868b9b433566e9f3cf6e5c79fbd3b95bf70ec7277d376cdbfc50d7"
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run(*args: str, cwd: Path = ROOT) -> str:
    result = subprocess.run(args, cwd=cwd, text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(args)}\n{result.stderr}")
    return result.stdout.strip()


def image_id(reference: str) -> str:
    value = run("podman", "image", "inspect", "--format", "{{.Id}}", reference)
    return value if value.startswith("sha256:") else f"sha256:{value}"


def image_digest(reference: str) -> str:
    value = run("podman", "image", "inspect", "--format", "{{.Digest}}", reference)
    if value and value.startswith("sha256:"):
        repo = reference.split("@", 1)[0].rsplit(":", 1)[0]
        if not repo.startswith(("localhost/", "docker.io/")):
            repo = "localhost/" + repo
        return f"{repo}@{value}"
    return image_id(reference)


def check_build_inputs() -> dict:
    """Verify Containerfiles, lockfiles, and vendored patches exist and are readable."""
    checked = []
    for name in IMAGES:
        cf = ROOT / "deploy/images" / f"{name}.Containerfile"
        if not cf.is_file():
            raise FileNotFoundError(f"Missing Containerfile: {cf}")
        checked.append({"image": name, "containerfile": cf.name, "sha256": sha256(cf)})
    for required in ("pyproject.toml", "uv.lock", "vendor/paperlocale/0.8.19/pyproject.toml",
                     "vendor/ocr-gateway/6c8ab24c/pyproject.toml",
                     "assets/fonts/provenance.json", "deploy/images/babeldoc-assets.json"):
        path = ROOT / required
        if not path.is_file():
            raise FileNotFoundError(f"Missing required build input: {required}")
    return {"status": "checked", "images": checked}


def build(selected: tuple[str, ...], manifest_path: Path = ROOT / "deploy/quadlet/images.json") -> dict:
    commit = run("git", "rev-parse", "HEAD")
    records: dict[str, dict] = {}
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(existing.get("images"), dict):
                records.update({k: v for k, v in existing["images"].items() if k in IMAGES})
        except (OSError, ValueError):
            pass

    seed_assets = ROOT / "deploy/images/babeldoc-assets"
    for name in selected:
        cf = ROOT / "deploy/images" / f"{name}.Containerfile"
        tag = f"localhost/paper-auto-v5-{name}:latest"
        command = [
            "podman", "build", "--layers=true", "--network", "host",
            "-f", str(cf), "-t", tag,
        ]
        if name == "app" and (seed_assets / ".cache/babeldoc").is_dir():
            command.extend(["-v", f"{seed_assets}:/seed-assets:ro"])
        command.append(str(ROOT))
        run(*command)
        records[name] = {
            "image": tag,
            "image_id": image_id(tag),
            "image_digest": image_digest(tag),
            "containerfile_sha256": sha256(cf),
        }

    manifest = {
        "schema_version": "2.0",
        "built_at": datetime.now(timezone.utc).isoformat(),
        "source_commit": commit,
        "base_images": {
            "python": PYTHON_BASE,
            "postgres": POSTGRES_BASE,
        },
        "images": records,
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def verify_images(manifest_path: Path = ROOT / "deploy/quadlet/images.json") -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    results = []
    for name, record in manifest.get("images", {}).items():
        actual_id = image_id(record["image_digest"])
        if actual_id != record["image_id"]:
            raise ValueError(f"Image ID mismatch for {name}: expected {record['image_id']}, got {actual_id}")
        cf = ROOT / "deploy/images" / f"{name}.Containerfile"
        if cf.is_file() and record.get("containerfile_sha256"):
            actual_cf = sha256(cf)
            if actual_cf != record["containerfile_sha256"]:
                raise ValueError(f"Containerfile changed since build for {name}")
        results.append({"image": name, "image_id": actual_id, "image_digest": record["image_digest"]})
    return {"status": "passed", "images": results}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Verify Containerfiles and build inputs")
    mode.add_argument("--build", action="store_true", help="Build selected container images")
    mode.add_argument("--verify", action="store_true", help="Verify local Podman images match images.json")
    parser.add_argument("--image", action="append", choices=IMAGES, help="Specific image(s) to build")
    parser.add_argument("--manifest", type=Path, default=ROOT / "deploy/quadlet/images.json")
    args = parser.parse_args(argv)
    if args.check:
        result = check_build_inputs()
    elif args.build:
        result = build(tuple(args.image) if args.image else IMAGES, args.manifest)
    else:
        result = verify_images(args.manifest)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"build_v5_images failed: {error}", file=sys.stderr)
        raise SystemExit(1)
