#!/usr/bin/env python3
"""Download and verify the pinned BabelDOC build assets; runtime never downloads."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import urllib.request
from pathlib import Path


def digest(data: bytes, algorithm: str) -> str:
    return hashlib.new(algorithm, data).hexdigest()


def prepare(cache: Path, manifest_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cache.mkdir(parents=True, exist_ok=True)
    downloaded = 0
    for row in manifest["files"]:
        relative = Path(row["file"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Unsafe asset path")
        destination = cache / relative
        if destination.is_file():
            data = destination.read_bytes()
            if len(data) == row["bytes"] and digest(data, "sha3_256" if "sha3_256" in row else "sha256") == row.get("sha3_256", row.get("sha256")):
                continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        request = urllib.request.Request(row["url"], headers={"User-Agent": "paper-auto-v5-build/0.2.0"})
        with urllib.request.urlopen(request, timeout=180) as response:
            data = response.read(4 * 1024 * 1024)
            chunks = [data]
            size = len(data)
            while chunk := response.read(4 * 1024 * 1024):
                chunks.append(chunk)
                size += len(chunk)
            data = b"".join(chunks)
        algorithm = "sha3_256" if "sha3_256" in row else "sha256"
        expected = row.get(algorithm)
        actual = digest(data, algorithm)
        if size != row["bytes"] or actual != expected:
            raise ValueError(f"Asset digest mismatch: {row['file']} bytes={size} algorithm={algorithm} actual={actual} expected={expected}")
        fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        downloaded += 1
    return {"status": "verified", "files": len(manifest["files"]), "downloaded": downloaded}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=Path("/opt/babeldoc-cache/.cache/babeldoc"))
    parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("babeldoc-assets.json"))
    args = parser.parse_args()
    print(json.dumps(prepare(args.cache, args.manifest), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
