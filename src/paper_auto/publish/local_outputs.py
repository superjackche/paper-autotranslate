"""Release local PDFs only after publishing a verified pair."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Iterable

from ..identity import canonical_json, output_key
from ..ir import sha256_file
from ..models import Output
from .webdav import ZoteroDAV

NAMES = {"mono": "zh.pdf", "dual": "bilingual.pdf"}


def read_verified(dav: ZoteroDAV, row: Output) -> bytes:
    if (row.state != "verified" or not row.published_at or row.kind not in NAMES
            or row.item_key != output_key(row.parent, row.job_id, row.kind)):
        raise ValueError("Unverified output")
    name = f"{row.parent or row.job_id}.zh-CN.{row.kind}.pdf"
    data, _ = dav.source(row.item_key, name)
    if len(data) != row.bytes or hashlib.sha256(data).hexdigest() != row.sha256:
        raise ValueError("WebDAV output hash mismatch")
    return data


def release_pair(root: Path, pair: str, rows: Iterable[Output]) -> int:
    outputs = list(rows)
    if len(outputs) != 2 or {r.kind for r in outputs} != set(NAMES):
        return 0
    if root.resolve() != root or len({r.parent for r in outputs}) != 1:
        return 0
    hashes = {r.kind: r.sha256 for r in outputs}
    if hashlib.sha256(canonical_json(hashes).encode()).hexdigest() != pair:
        return 0
    paths = []
    for row in outputs:
        if (row.job_id != root.name or row.state != "verified" or not row.published_at
                or row.item_key != output_key(row.parent, root.name, row.kind)):
            return 0
        name = NAMES[row.kind]
        candidates = [("outputs", name), ("paperlocale/outputs", name)]
        if row.kind == "mono":
            candidates.extend([
                ("babeldoc-output", "prepared.no_watermark.zh-CN.mono.pdf"),
                ("paperlocale/render_output", "translated.pdf"),
            ])
        for folder, filename in candidates:
            path = root / folder / filename
            if path.resolve() != path:
                return 0
            if not path.is_file():
                continue
            if path.stat().st_size != row.bytes or sha256_file(path) != row.sha256:
                if folder == "outputs":
                    return 0
                continue
            paths.append(path)
    for path in paths:
        path.unlink(missing_ok=True)
    return len(paths)
