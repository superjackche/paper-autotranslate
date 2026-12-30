#!/usr/bin/env python3
"""Render source-safe Quadlet templates using only recorded immutable image IDs."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STATE = Path.home() / ".local/state/paper-auto-v5"
DEFAULT_OCR_STATE = Path.home() / ".local/state/ocr-gateway"
SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SERVICE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]*$")
PLACEHOLDER = re.compile(r"@([A-Z][A-Z0-9_]*)@")
IMAGE_KEYS = {
    "POSTGRES_IMAGE": "postgres",
    "APP_IMAGE": "app",
    "INDEX_IMAGE": "index",
    "OCR_IMAGE": "ocr",
}
LEGACY_IMAGE_ALIASES = {
    "API_IMAGE": ("api", "app"),
    "ENGINE_A_IMAGE": ("engine-a", "app"),
    "ENGINE_B_IMAGE": ("engine-b", "app"),
    "BACKUP_IMAGE": ("backup", "app"),
}
TEMPLATES = (
    "paper-v5-network.network",
    "paper-v5-egress.network",
    "paper-v5-postgres.container",
    "paper-v5-api.container",
    "paper-v5-dispatch.service",
    "paper-v5-index.container",
    "paper-v5-ocr.container",
    "paper-job@.container",
    "paper-compat@.container",
    "paper-v5-backup.container",
    "paper-v5-backup.timer",
)


class RenderError(ValueError):
    pass


def load_images(path: Path) -> dict[str, str]:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise RenderError("Image manifest must be a regular non-symlink file")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RenderError(f"Cannot read image manifest: {path}") from error
    images = value.get("images") if isinstance(value, dict) else None
    if not isinstance(images, dict):
        raise RenderError("Image manifest must contain an images object")
    if any(word in path.name.lower() for word in ("secret", "credential", "token")):
        raise RenderError("Image manifest path must not name credentials")
    resolved = {}
    for placeholder, key in IMAGE_KEYS.items():
        if placeholder == "POSTGRES_IMAGE":
            digest = value.get("base_images", {}).get("postgres")
            if isinstance(digest, str) and digest.startswith("docker.io/library/postgres@"):
                pass
            elif isinstance(digest, str) and SHA256.fullmatch(digest):
                digest = "docker.io/library/postgres@" + digest.removeprefix("sha256:")
            else:
                digest = None
        else:
            record = images.get(key)
            if record is None and key == "app":
                record = images.get("api")
            digest = record.get("image_digest") if isinstance(record, dict) else None
            if digest is None and isinstance(record, dict):
                digest = record.get("image_id")
        if not isinstance(digest, str) or not re.fullmatch(
                r"(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}|sha256:[0-9a-f]{64}", digest):
            raise RenderError(f"Missing or non-immutable image ID for {key}")
        resolved[placeholder] = digest
    for placeholder, candidates in LEGACY_IMAGE_ALIASES.items():
        for key in candidates:
            record = images.get(key)
            digest = record.get("image_digest") or record.get("image_id") if isinstance(record, dict) else None
            if isinstance(digest, str) and re.fullmatch(
                    r"(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}|sha256:[0-9a-f]{64}", digest):
                resolved[placeholder] = digest
                break
    return resolved


def validate_path(path: Path) -> Path:
    path = path.expanduser()
    if not path.is_absolute() or any(character in str(path) for character in "\n\r\x00"):
        raise RenderError(f"Path must be an absolute single-line path: {path}")
    return path


def systemd_path(value: Path) -> str:
    """Escape whitespace/control bytes without changing path separators."""
    result = []
    for byte in value.as_posix().encode():
        char = chr(byte)
        if char.isascii() and (char.isalnum() or char in "/_.-"):
            result.append(char)
        else:
            result.append(f"\\x{byte:02x}")
    return "".join(result)


def volume(value: str) -> str:
    parts = value.split(":")
    source = parts[0]
    options = parts[-1] if len(parts) >= 2 else ""
    if not source or len(parts) not in (2, 3):
        raise RenderError(f"Invalid bind mount: {value}")
    if source.startswith("%E/") or Path(source).is_absolute():
        if source.startswith("%E/"):
            suffix = source[3:]
        else:
            suffix = source.lstrip("/")
        if not suffix or any(part in {"", ".", ".."} for part in suffix.split("/")):
            raise RenderError(f"Unsafe state path: {value}")
        if "\n" in value or "\r" in value or "\\" in value:
            raise RenderError("Unsafe state path")
        if len(parts) == 3 and (not parts[1].startswith("/") or ".." in Path(parts[1]).parts):
            raise RenderError(f"Invalid mount target: {value}")
    elif len(parts) != 3 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", source):
        raise RenderError(f"Invalid named volume: {value}")
    if not options or not set(options.split(",")) <= {"ro", "rw", "noexec", "nosuid", "nodev", "z", "Z"}:
        raise RenderError(f"Invalid mount options: {value}")
    return value


def secret_file(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        raise RenderError(f"Secret file is missing or unsafe: {path}")
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise RenderError(f"Secret file must be mode 0600: {path}")


def render_template(text: str, images: dict[str, str], *, ocr_state_dir: Path | None = None) -> str:
    text = text.replace("@QUADLET_INITDB_DIR@", str(Path(__file__).resolve().parents[1] / "deploy/quadlet"))
    if ocr_state_dir is not None:
        replacement = str(ocr_state_dir) if "@OCR_STATE_DIR@" in text and any(
            line.startswith("Volume=") and "@OCR_STATE_DIR@" in line
            for line in text.splitlines()
        ) else systemd_path(ocr_state_dir)
        text = text.replace("@OCR_STATE_DIR@", replacement)
    used = PLACEHOLDER.findall(text)
    if any(name not in images for name in used):
        raise RenderError("Unknown image placeholder")
    rendered = PLACEHOLDER.sub(lambda match: images[match.group(1)], text)
    for line in rendered.splitlines():
        if line.startswith("Image=") and not re.fullmatch(
                r"(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}|sha256:[0-9a-f]{64}",
                line.removeprefix("Image=")):
            raise RenderError("Rendered unit contains a mutable image reference")
    return rendered


def systemd_escape(value: str) -> str:
    """Escape a state-relative path using systemd unit path rules."""
    if not value or value.startswith("/") or value.endswith("/") or "\n" in value or "\r" in value:
        raise RenderError("Invalid systemd path")
    if value == "-":
        return "\\x2d"
    if value.startswith("-"):
        value = "-" + value
    result = []
    for byte in value.encode("utf-8"):
        char = chr(byte)
        if char.isalnum() and char.isascii() or char in "_.-":
            result.append(char)
        elif char == "/":
            result.append("-")
        else:
            result.append(f"\\x{byte:02x}")
    return "".join(result)


def write_unit(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fchmod(stream.fileno(), 0o600)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def generate_units(template_root: Path, images_path: Path, output_dir: Path,
                   *, state_dir: Path = DEFAULT_STATE,
                   ocr_state_dir: Path | None = None) -> dict[str, str]:
    template_root = Path(template_root)
    if template_root.is_symlink() or not template_root.is_dir():
        raise RenderError("Template directory must be a real directory")
    output_dir = validate_path(Path(output_dir))
    state_dir = validate_path(Path(state_dir))
    if state_dir.is_symlink():
        raise RenderError("Runtime state directory must not be a symlink")
    if not output_dir.is_relative_to(state_dir):
        raise RenderError("Unit output directory must be inside the runtime state directory")
    if ocr_state_dir is None:
        ocr_state_dir = (DEFAULT_OCR_STATE if state_dir == DEFAULT_STATE
                         and DEFAULT_OCR_STATE.is_dir() else state_dir / "ocr")
    ocr_state_dir = validate_path(Path(ocr_state_dir))
    if ocr_state_dir.is_symlink():
        raise RenderError("OCR state directory must not be a symlink")
    images = load_images(Path(images_path))
    units = {}
    for name in TEMPLATES:
        path = template_root / f"{name}.in"
        if path.is_symlink() or not path.is_file():
            raise RenderError(f"Template must be a regular non-symlink file: {path}")
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            raise RenderError(f"Cannot read template: {path}") from error
        rendered_lines = []
        for line in text.splitlines():
            replacement = str(state_dir) if line.startswith("Volume=") else systemd_path(state_dir)
            rendered_lines.append(line.replace("%E", replacement))
        units[name] = render_template("\n".join(rendered_lines), images,
                                      ocr_state_dir=ocr_state_dir)
    for name, text in units.items():
        if not name.endswith((".container", ".service", ".timer", ".network")):
            raise RenderError(f"Unsupported unit name: {name}")
        for line in text.splitlines():
            if line.startswith("Volume="):
                volume(line.removeprefix("Volume="))
        if name.startswith("paper-job@") or name.startswith("paper-compat@"):
            if not name.endswith(("@.container", "@.service")):
                raise RenderError(f"Unsupported template unit: {name}")
        elif not SERVICE_NAME.fullmatch(name):
            raise RenderError(f"Unsafe unit name: {name}")
    return units


def install_units(template_root: Path, images_path: Path, output_dir: Path,
                  *, state_dir: Path = DEFAULT_STATE,
                  ocr_state_dir: Path | None = None,
                  secret_paths: tuple[Path, ...] = ()) -> dict:
    units = generate_units(template_root, images_path, output_dir, state_dir=state_dir,
                           ocr_state_dir=ocr_state_dir)
    if not output_dir.is_dir() or output_dir.is_symlink():
        raise RenderError("Unit output directory must already exist and not be a symlink")
    for path in secret_paths:
        secret_file(validate_path(path))
    for name in units:
        destination = output_dir / name
        if destination.is_symlink():
            raise RenderError(f"Unit destination must not be a symlink: {destination}")
    for name, text in units.items():
        write_unit(output_dir / name, text)
    return {"status": "rendered", "units": sorted(units),
            "sha256": {name: hashlib.sha256(text.encode()).hexdigest() for name, text in units.items()}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--templates", type=Path, default=ROOT / "deploy/quadlet")
    parser.add_argument("--images", type=Path, default=ROOT / "deploy/quadlet/images.json")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_STATE / "quadlet")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--ocr-state-dir", type=Path,
                        help="Existing OCR gateway state directory; defaults to the live gateway state for production")
    parser.add_argument("--secret-file", type=Path, action="append", default=[],
                        help="Existing 0600 credential file to validate; never read or copied")
    parser.add_argument("--check", action="store_true", help="Validate without writing units")
    parser.add_argument("--install", action="store_true",
                        help="Also install rendered units into user Quadlet/systemd directories and daemon-reload")
    options = parser.parse_args(argv)
    output_dir = validate_path(options.output_dir)
    state_dir = validate_path(options.state_dir)
    secrets = tuple(validate_path(path) for path in options.secret_file)
    ocr_state_dir = validate_path(options.ocr_state_dir) if options.ocr_state_dir else None
    if options.check:
        rendered = generate_units(options.templates, options.images, output_dir, state_dir=state_dir,
                                  ocr_state_dir=ocr_state_dir)
        result = {"status": "checked", "units": sorted(rendered),
                  "sha256": {name: hashlib.sha256(text.encode()).hexdigest()
                             for name, text in rendered.items()}}
    else:
        output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        result = install_units(options.templates, options.images, output_dir, state_dir=state_dir,
                               ocr_state_dir=ocr_state_dir, secret_paths=secrets)
        if options.install:
            import subprocess
            quadlet_dir = Path.home() / ".config/containers/systemd"
            systemd_dir = Path.home() / ".config/systemd/user"
            quadlet_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            systemd_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            for name in result["units"]:
                src = output_dir / name
                dest_dir = quadlet_dir if name.endswith((".container", ".network")) else systemd_dir
                write_unit(dest_dir / name, src.read_text(encoding="utf-8"))
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
            result["installed"] = True
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RenderError as error:
        print(f"quadlet render failed: {error}", file=sys.stderr)
        raise SystemExit(1)
