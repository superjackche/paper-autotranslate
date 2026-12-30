"""Select a deterministic, SHA-ordered private regression corpus.

The input is a private JSON file (never committed): a list of objects with ``path``,
``sha256`` and ``category``. Public supplements are opt-in through ``supplemental``
entries or a directory passed with ``--supplement``. Titles and Zotero keys are not
part of the selection identity and are never emitted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

QUOTAS = {
    "ieee-dual-column": 10,
    "acm": 5,
    "arxiv-ai": 10,
    "math": 10,
    "complex-table-figure": 5,
    "scan-font-anomaly": 10,
}
TOTAL = sum(QUOTAS.values())
SHA256_CHARS = frozenset("0123456789abcdef")


class CorpusError(ValueError):
    pass


def load_candidates(paths: list[Path], *, supplemental: bool = False) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in paths:
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CorpusError(f"cannot read corpus manifest: {path}") from exc
        entries = payload.get("documents", payload.get("corpus")) if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            raise CorpusError("manifest must be a list or contain documents/corpus list")
        for raw in entries:
            if not isinstance(raw, dict):
                raise CorpusError("each corpus entry must be an object")
            record = dict(raw)
            record["supplemental"] = bool(record.get("supplemental", supplemental))
            records.append(record)
    return records


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def select_corpus(
    records: list[dict[str, Any]], *, quotas: dict[str, int] | None = None,
    verify_sha: bool = True,
) -> list[dict[str, str]]:
    """Return private records ordered by (category, sha256), without private labels.

    Supplements fill a quota only after configured private candidates are exhausted.
    Every PDF is hashed; the declared digest must match. Duplicate sources cannot
    fill two slots.
    """
    quotas = dict(QUOTAS if quotas is None else quotas)
    for record in records:
        record.setdefault("supplemental", False)
    for category, count in quotas.items():
        available = [row for row in records if row.get("category") == category]
        unique = len({row.get("sha256") for row in available if isinstance(row.get("sha256"), str)})
        if unique < count:
            raise CorpusError(f"insufficient quota for {category}: required {count}, available {unique}")
    if any(not isinstance(count, int) or count < 0 for count in quotas.values()):
        raise CorpusError("quotas must be non-negative integers")
    selected: list[dict[str, str]] = []
    seen: set[str] = set()
    for category, count in quotas.items():
        available: list[tuple[str, dict[str, Any]]] = []
        for record in records:
            if record.get("category") != category:
                continue
            source = record.get("path")
            digest = record.get("sha256")
            if not isinstance(source, str) or not source:
                raise CorpusError(f"{category}: missing path")
            if not isinstance(digest, str) or len(digest) != 64 or set(digest) - SHA256_CHARS:
                raise CorpusError(f"{category}: invalid sha256")
            if verify_sha:
                pdf = Path(source)
                if not pdf.is_file() or sha256_file(pdf) != digest:
                    raise CorpusError(f"{category}: source SHA mismatch")
            available.append((digest, record))
        available.sort(key=lambda pair: (pair[1]["supplemental"], pair[0], pair[1]["path"]))
        chosen = available[:count]
        for digest, record in chosen:
            if digest in seen:
                raise CorpusError(f"duplicate source across categories: {digest}")
            seen.add(digest)
            selected.append({"sha256": digest, "path": record["path"], "category": category,
                             "supplemental": record["supplemental"]})
    return selected


def select_manifest(
    paths: list[Path], *, supplement: Path | None = None, verify_sha: bool = True,
) -> dict[str, Any]:
    records = load_candidates(paths)
    if supplement is not None:
        records.extend(load_candidates([supplement], supplemental=True))
    selected = select_corpus(records, verify_sha=verify_sha)
    # Explicit, actionable quota failure rather than silently returning 49 papers.
    for category, quota in QUOTAS.items():
        if sum(row["category"] == category for row in selected) != quota:
            raise CorpusError(f"insufficient quota for {category}: required {quota}")
    return {"schema_version": "1.0", "selection": "category-then-source-sha256",
            "document_count": len(selected), "documents": selected}


def write_private(path: Path, manifest: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, action="append", required=True,
                        help="private candidate JSON; repeat for multiple manifests")
    parser.add_argument("--supplement", type=Path,
                        help="private JSON of same-category public supplements")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = select_manifest(args.manifest, supplement=args.supplement)
    except CorpusError as exc:
        parser.exit(2, f"error: {exc}\n")
    write_private(args.output, result)
    print(json.dumps({"selected": result["document_count"], "output": str(args.output)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
