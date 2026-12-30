"""Exact V4 source, profile, job and Zotero output identity algorithms."""

import base64
import hashlib
import json
import re
from typing import Any

ZOTERO_KEY = re.compile(r"^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$")
JOB_ID = re.compile(r"^[0-9a-f]{64}$")
TAG = "paper-auto:"
TERMINAL = {"done", "skipped", "cancelled", "failed"}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_digest(value: str) -> str:
    return digest(value.encode())


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def profile_hash(config: dict[str, Any]) -> str:
    keys = ("model", "model_base", "language_in", "language_out", "profile_revision")
    profile = {key: config[key] for key in keys}
    if config.get("paddle_config_sha256"):
        profile["paddle_config_sha256"] = config["paddle_config_sha256"]
    return digest(json.dumps(profile, sort_keys=True).encode())


def v5_profile_hash(
    source_sha256: str, mode: str, engine: str, model_policy: str,
    outputs: list[str], revision: int = 0,
) -> str:
    return text_digest(canonical_json({
        "mode": mode, "engine": engine, "model_policy": model_policy,
        "outputs": outputs, "source_sha256": source_sha256,
        "language_in": "en", "language_out": "zh-CN", "profile_revision": revision,
    }))


def job_id(source_sha256: str, profile: str, generation: int = 0, replaces_job: str = "") -> str:
    value = source_sha256 + profile
    if generation:
        value += str(generation) + replaces_job
    return text_digest(text_digest(value))


def output_key(parent: str, job: str, kind: str) -> str:
    encoded = base64.b32encode(hashlib.sha256((parent + job + kind).encode()).digest()).decode().rstrip("=")
    return encoded[:8].replace("O", "8")


def marker(parent: str, job: str, kind: str) -> str:
    return f"{TAG}{parent}:{job}:{kind}"


def validate_source(source: str) -> bool:
    return isinstance(source, str) and ZOTERO_KEY.fullmatch(source) is not None


def redo_delay(generation: int) -> int:
    return min(60 * 2 ** min(max(generation, 1) - 1, 4), 900)
