"""Check repository documentation links and tracked runtime-data boundaries."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit

LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
FORBIDDEN_PARTS = {
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "state",
    "staging",
}
FORBIDDEN_NAMES = {"config.local.toml", "instance.lock", "jobs.sqlite3"}
SKIPPED_DIRECTORIES = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "dist"}


def check_markdown_file(path: Path, *, root: Path | None = None) -> list[str]:
    errors = []
    display = path.relative_to(root) if root is not None else path.name
    text = path.read_text(encoding="utf-8")
    for target in LINK.findall(text):
        target = target.strip().split(maxsplit=1)[0].strip("<>")
        parsed = urlsplit(target)
        if parsed.scheme or parsed.netloc or not parsed.path:
            continue
        local = unquote(parsed.path)
        if not (path.parent / local).exists():
            errors.append(f"{display}: missing local link target: {target}")
    return errors


def check_tracked_artifacts(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=True,
        stdout=subprocess.PIPE,
    )
    errors = []
    for raw_name in result.stdout.decode().split("\0"):
        if not raw_name:
            continue
        path = Path(raw_name)
        if (
            path.suffix == ".token"
            or path.name in FORBIDDEN_NAMES
            or any(part in FORBIDDEN_PARTS for part in path.parts)
        ):
            errors.append(f"tracked runtime artifact is forbidden: {raw_name}")
    return errors


def check_repository(root: Path) -> list[str]:
    errors = check_tracked_artifacts(root)
    for directory, subdirectories, filenames in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name not in SKIPPED_DIRECTORIES]
        for filename in filenames:
            if filename.endswith(".md"):
                path = Path(directory) / filename
                errors.extend(check_markdown_file(path, root=root))
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", type=Path, default=Path.cwd())
    args = parser.parse_args()
    errors = check_repository(args.root.resolve())
    for error in errors:
        print(error)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
