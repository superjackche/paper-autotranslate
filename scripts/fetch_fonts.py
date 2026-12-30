#!/usr/bin/env python3
"""Download and SHA-256 verify open-licensed fonts listed in assets/fonts/provenance.json."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch & verify Paper AutoTranslate fonts")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "assets" / "fonts" / "provenance.json",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "assets" / "fonts",
    )
    parser.add_argument("--check", action="store_true", help="Verify existing files without downloading")
    args = parser.parse_args(argv)

    data = json.loads(args.manifest.read_text(encoding="utf-8"))
    fonts = data.get("files") or data.get("fonts") or []
    if not fonts:
        raise SystemExit(f"No font entries found in {args.manifest}")
    args.dest.mkdir(parents=True, exist_ok=True)

    for entry in fonts:
        name = entry["file"]
        expected_sha = entry["sha256"]
        url = entry["source_url"]
        target = args.dest / name
        if target.is_file() and sha256_file(target) == expected_sha:
            print(f"[OK] {name}")
            continue
        if args.check:
            print(f"[MISSING/MISMATCH] {name}", file=sys.stderr)
            return 1
        print(f"[FETCH] {name} <- {url}", flush=True)
        tmp = target.with_suffix(target.suffix + ".part")
        try:
            urllib.request.urlretrieve(url, tmp)
            actual = sha256_file(tmp)
            if actual != expected_sha:
                raise ValueError(f"SHA-256 mismatch for {name}: got {actual}, expected {expected_sha}")
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
