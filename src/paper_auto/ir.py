"""Version 1.0 canonical Document IR and durable artifact storage."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from jsonschema import Draft202012Validator

SCHEMA_VERSION = "1.0"
SEGMENT_KINDS = {
    "body", "caption", "table_note", "figure_note", "reference",
    "table_cell", "formula", "header_footer",
}
VALIDATION_STATUSES = {"passed", "failed", "manual_review"}
SHA256 = re.compile(r"^[0-9a-f]{64}$")

SEGMENT_SCHEMA = {
    "type": "object",
    "required": ["schema_version", "document_sha256", "segment_id", "occurrence_id",
                 "kind", "source", "locations", "protected_objects", "font_style",
                 "glossary_version"],
    "properties": {
        "schema_version": {"const": "1.0"},
        "document_sha256": SHA256.pattern and {"type": "string", "pattern": SHA256.pattern},
        "segment_id": {"type": "string", "minLength": 1},
        "occurrence_id": SHA256.pattern and {"type": "string", "pattern": SHA256.pattern},
        "kind": {"enum": sorted(SEGMENT_KINDS)},
        "source": {"type": "string"},
        "locations": {"type": "array", "minItems": 1, "items": {
            "type": "object", "required": ["page", "bbox", "frame_id"],
            "properties": {"page": {"type": "integer", "minimum": 1},
                           "bbox": {"type": "array", "minItems": 4, "maxItems": 4,
                                    "items": {"type": "number"}},
                           "frame_id": {"type": "string", "minLength": 1}},
        }},
        "protected_objects": {"type": "array"},
        "font_style": {"type": "object"},
        "glossary_version": {"type": "string"},
        "paperlocale_segment_id": {"type": "string"},
        "identity_source": {"enum": ["glyphs", "geometry"]},
    },
}

TRANSLATION_SCHEMA = {
    "type": "object",
    "required": ["schema_version", "document_sha256", "occurrence_id", "segment_id",
                 "target", "provider", "requested_model", "route_reason",
                 "validation_status", "quality_flags", "translation_sha256", "updated_at"],
    "properties": {
        "schema_version": {"const": "1.0"},
        "document_sha256": {"type": "string", "pattern": SHA256.pattern},
        "occurrence_id": {"type": "string", "pattern": SHA256.pattern},
        "segment_id": {"type": "string", "minLength": 1},
        "target": {"type": "string"},
        "provider": {"type": "string", "minLength": 1},
        "requested_model": {"type": "string", "minLength": 1},
        "actual_model": {"type": ["string", "null"]},
        "route_reason": {"type": "string"},
        "validation_status": {"enum": sorted(VALIDATION_STATUSES)},
        "quality_flags": {"type": "array", "items": {"type": "string"}},
        "translation_sha256": {"type": "string", "pattern": SHA256.pattern},
        "updated_at": {"type": "string"},
        "v5_provenance": {"type": "object"},
    },
    "allOf": [{"if": {"properties": {"actual_model": {"const": None}}},
               "then": {"properties": {"quality_flags": {"contains": {"const": "model_unverified"}}}}}],
}

ARTIFACT_SCHEMA = {
    "type": "object", "required": ["path", "sha256", "bytes"],
    "properties": {"path": {"type": "string", "minLength": 1},
                   "sha256": {"type": "string", "pattern": SHA256.pattern},
                   "bytes": {"type": "integer", "minimum": 0}},
}


class IRValidationError(ValueError):
    """The canonical document is malformed or internally inconsistent."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def segment_id(source: str) -> str:
    """PaperLocale's stable text identity: newline normalization and outer strip only."""
    return hashlib.sha256(source.replace("\r\n", "\n").replace("\r", "\n").strip().encode()).hexdigest()


def _glyph(page: int, origin: Iterable[float], text: str) -> list[Any]:
    return [int(page), round(float(origin[0]), 4), round(float(origin[1]), 4), ord(text)]


def occurrence_id(document_sha256: str, glyphs: Iterable[Iterable[Any]]) -> str:
    unique = {canonical_json(list(glyph)) for glyph in glyphs}
    payload = {"document_sha256": document_sha256, "glyphs": sorted(unique)}
    return hashlib.sha256(canonical_json(payload).encode()).hexdigest()


def geometry_occurrence_id(document_sha256: str, page: int, rect: Iterable[float],
                           text: str, kind: str) -> str:
    payload = {"document_sha256": document_sha256, "page": int(page),
               "rect": [round(float(v), 4) for v in rect], "text": text, "kind": kind}
    return hashlib.sha256(canonical_json(payload).encode()).hexdigest()


def glyphs_from_parts(parts: Iterable[dict]) -> list[list[Any]]:
    glyphs: list[list[Any]] = []
    for part in parts:
        page = int(part.get("page", 1))
        for char in part.get("chars") or []:
            origin = char.get("origin")
            text = char.get("text", "")
            if origin is not None and len(origin) >= 2 and len(text) == 1:
                glyphs.append(_glyph(page, origin, text))
    return sorted(glyphs, key=canonical_json)


def _validate(row: dict, schema: dict, label: str) -> None:
    errors = sorted(Draft202012Validator(schema).iter_errors(row), key=lambda e: list(e.path))
    if errors:
        error = errors[0]
        raise IRValidationError(f"{label} at {list(error.path)}: {error.message}")


def validate_segment(row: dict) -> None:
    _validate(row, SEGMENT_SCHEMA, "segment")
    if row["segment_id"] != segment_id(row["source"]):
        raise IRValidationError("segment_id does not match provider source")


def validate_translation(row: dict) -> None:
    _validate(row, TRANSLATION_SCHEMA, "translation")
    if row["translation_sha256"] != hashlib.sha256(row["target"].encode()).hexdigest():
        raise IRValidationError("translation_sha256 does not match target")


def safe_relative_path(value: str | PurePosixPath) -> PurePosixPath:
    path = PurePosixPath(value)
    if (path.is_absolute() or not path.parts or ".." in path.parts or "\\" in value
            or ":" in value or any(not part or part == "." for part in path.parts)):
        raise IRValidationError(f"unsafe relative artifact path: {value!r}")
    return path


def resolve_artifact(root: Path, value: str) -> Path:
    relative = safe_relative_path(value)
    base = root.resolve()
    candidate = base.joinpath(*relative.parts)
    if not candidate.resolve().is_relative_to(base):
        raise IRValidationError(f"artifact path escapes job directory: {value!r}")
    return candidate


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write one complete file, fsync it and its directory, then atomically rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def write_json(path: Path, value: Any) -> None:
    atomic_write_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2,
                                        allow_nan=False) + "\n").encode())


def write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    data = "".join(canonical_json(row) + "\n" for row in rows).encode()
    atomic_write_bytes(path, data)


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    try:
        with Path(path).open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                if not line.strip():
                    raise IRValidationError(f"blank JSONL record at {path}:{number}")
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as error:
                    raise IRValidationError(f"bad JSONL at {path}:{number}: {error.msg}") from error
                if not isinstance(row, dict):
                    raise IRValidationError(f"non-object JSONL at {path}:{number}")
                rows.append(row)
    except UnicodeDecodeError as error:
        raise IRValidationError(f"invalid UTF-8 JSONL: {path}") from error
    return rows


def artifact_record(root: Path, relative: str) -> dict:
    path = resolve_artifact(root, relative)
    if not path.is_file():
        raise FileNotFoundError(path)
    return {"path": str(safe_relative_path(relative)), "sha256": sha256_file(path),
            "bytes": path.stat().st_size}


def verify_artifacts(root: Path, artifacts: Iterable[dict]) -> None:
    for artifact in artifacts:
        _validate(artifact, ARTIFACT_SCHEMA, "artifact")
        actual = artifact_record(root, artifact["path"])
        if actual["sha256"] != artifact["sha256"] or actual["bytes"] != artifact["bytes"]:
            raise IRValidationError(f"artifact hash or bytes mismatch: {artifact['path']}")


@dataclass
class CanonicalDocument:
    document_sha256: str
    segments: list[dict] = field(default_factory=list)
    translations: list[dict] = field(default_factory=list)
    preserved_blocks: list[dict] = field(default_factory=list)
    glossary_version: str = ""
    metadata: dict = field(default_factory=dict)

    def validate(self) -> None:
        if not SHA256.fullmatch(self.document_sha256):
            raise IRValidationError("invalid document SHA")
        occurrences = set()
        for row in self.segments:
            validate_segment(row)
            if row["document_sha256"] != self.document_sha256:
                raise IRValidationError("segment document SHA mismatch")
            if row["occurrence_id"] in occurrences:
                raise IRValidationError(f"duplicate occurrence: {row['occurrence_id']}")
            occurrences.add(row["occurrence_id"])
            if not any(loc["frame_id"] == row["occurrence_id"] for loc in row["locations"]):
                raise IRValidationError("frame_id must equal occurrence_id")
        by_occurrence = {row["occurrence_id"]: row for row in self.segments}
        translation_occurrences = set()
        for row in self.translations:
            validate_translation(row)
            if row["document_sha256"] != self.document_sha256:
                raise IRValidationError("translation document SHA mismatch")
            if row["occurrence_id"] in translation_occurrences:
                raise IRValidationError(f"duplicate translation occurrence: {row['occurrence_id']}")
            translation_occurrences.add(row["occurrence_id"])
            segment = by_occurrence.get(row["occurrence_id"])
            if segment is None or segment["segment_id"] != row["segment_id"]:
                raise IRValidationError("translation has no matching segment occurrence")

    def write(self, root: Path) -> None:
        self.validate()
        write_jsonl(root / "segments.jsonl", self.segments)
        write_jsonl(root / "translations.jsonl", self.translations)

    @classmethod
    def read(cls, root: Path, document_sha256: str | None = None) -> CanonicalDocument:
        segments = read_jsonl(root / "segments.jsonl")
        translations = read_jsonl(root / "translations.jsonl")
        if not segments:
            raise IRValidationError("canonical document has no segments")
        document = cls(document_sha256 or segments[0]["document_sha256"], segments, translations)
        document.validate()
        return document


def map_paperlocale(root: Path, document_sha256: str, *, glossary_version: str = "",
                    source_pages: int | None = None) -> CanonicalDocument:
    """Map logical PaperLocale units, retaining all of their physical frames.

    ``layout_plan.groups`` lists the blocks belonging to each provider unit.
    ``source_locations`` supplies the exact provider source and regions. Thus a
    cross-page paragraph has one occurrence, while identical paragraphs at
    different coordinates retain distinct occurrence IDs.
    """
    root = Path(root)
    plan = json.loads((root / "layout_plan.json").read_text(encoding="utf-8"))
    locations = json.loads((root / "source_locations.json").read_text(encoding="utf-8"))
    blocks = {str(block["id"]): block for block in plan.get("blocks", [])}
    upstream_segments = read_jsonl(root / "segments.jsonl")
    source_by_id = {str(row["id"]): row["source"] for row in upstream_segments}
    upstream_translations = read_jsonl(root / "translations.jsonl") if (
        root / "translations.jsonl").is_file() else []
    translation_by_id = {str(row["id"]): row for row in upstream_translations}
    translation_by_segment = {segment_id(str(row["source"])): row
                              for row in upstream_translations if row.get("source") is not None}
    translation_by_source = {str(row["source"]): row for row in upstream_translations
                             if row.get("source") is not None}
    grouped_blocks = {str(block_id) for group in plan.get("groups", []) for block_id in group}
    segments: list[dict] = []
    preserved: list[dict] = []
    seen: set[str] = set()

    def preserve(block: dict, reason: str) -> None:
        kind = block.get("kind")
        canonical_kind = "body" if kind == "body" else (
            block.get("note_kind") if block.get("note_kind") in {"figure_note", "table_note"}
            else "caption" if kind == "caption" else str(kind or "preserved"))
        preserved.append({"id": block["id"], "page": block.get("page"),
                          "rect": block.get("rect"), "text": block.get("text", ""),
                          "kind": canonical_kind, "reason": reason})

    for group in plan.get("groups", []):
        members = [blocks[str(block_id)] for block_id in group if str(block_id) in blocks]
        if not members:
            raise IRValidationError("layout group references no blocks")
        if any(block.get("kind") not in {"body", "caption"} for block in members):
            for block in members:
                preserve(block, block.get("preserve_reason") or "not_eligible_segment")
            continue
        # Upstream block IDs differ from unit IDs. Geometry links the two without
        # guessing from text, which may occur at several physical locations.
        candidate_locations = [location for location in locations if any(
            region.get("page") == block.get("page") and
            all(abs(float(a) - float(b)) <= 0.01 for a, b in zip(
                region.get("rect", []), block.get("rect", [])))
            for block in members for region in location.get("regions", []))]
        unit_locations: dict[str, list[dict]] = {}
        for location in candidate_locations:
            unit_locations.setdefault(str(location["id"]), []).append(location)
        # Prefer a unit ID that exists upstream. When several physical entries
        # share that ID they are frames of one occurrence, not duplicates.
        exact = [
            (unit_id, rows) for unit_id, rows in unit_locations.items() if unit_id in source_by_id
        ]
        if not exact:
            # PaperLocale merges contiguous same-page native blocks into one
            # writing frame. Match the union of each contiguous member run so
            # list items and wrapped paragraphs retain their provider identity.
            runs = []
            for start, block in enumerate(members):
                page = int(block.get("page", 1))
                rect = [float(value) for value in block.get("rect", [0, 0, 0, 0])]
                for end in range(start + 1, len(members) + 1):
                    if end - 1 > start:
                        following = members[end - 1]
                        if int(following.get("page", 1)) != page:
                            break
                        other = [float(value) for value in following.get("rect", [0, 0, 0, 0])]
                        rect = [
                            min(rect[0], other[0]),
                            min(rect[1], other[1]),
                            max(rect[2], other[2]),
                            max(rect[3], other[3]),
                        ]
                    runs.append((start, end, page, rect))

            def covers_group(location):
                regions = location.get("regions", [])
                used = [False] * len(members)

                def assign(index):
                    if index == len(regions):
                        return all(used)
                    region = regions[index]
                    page = int(region.get("page", 1))
                    values = region.get("rect", [])
                    if len(values) != 4:
                        return False
                    for start, end, run_page, run_rect in runs:
                        if run_page != page or any(used[start:end]):
                            continue
                        if any(abs(float(a) - float(b)) > 0.01 for a, b in zip(values, run_rect)):
                            continue
                        used[start:end] = [True] * (end - start)
                        if assign(index + 1):
                            return True
                        used[start:end] = [False] * (end - start)
                    return False

                return bool(regions) and assign(0)

            candidate_locations = [location for location in locations if covers_group(location)]
            unit_locations = {}
            for location in candidate_locations:
                unit_locations.setdefault(str(location["id"]), []).append(location)
            exact = [(unit_id, rows) for unit_id, rows in unit_locations.items() if unit_id in source_by_id]
        if len(exact) == 1:
            upstream_id, rows = exact[0]
            source = source_by_id[upstream_id]
        else:
            sources = {row.get("source") for rows in unit_locations.values() for row in rows
                       if row.get("source") in source_by_id.values()}
            if len(sources) != 1:
                raise IRValidationError("logical unit has no unique upstream provider source")
            source = sources.pop()
            upstream_id = next(row_id for row_id, value in source_by_id.items() if value == source)
            rows = unit_locations.get(upstream_id, [])
        parts = [part for block in members for part in block.get("parts") or []]
        glyphs = glyphs_from_parts(parts)
        if glyphs:
            identity_source = "glyphs"
            oid = occurrence_id(document_sha256, glyphs)
        else:
            identity_source = "geometry"
            rects = [[block.get("page", 1), *block.get("rect", [0, 0, 0, 0])] for block in members]
            oid = hashlib.sha256(canonical_json({"document_sha256": document_sha256,
                                                 "rects": rects}).encode()).hexdigest()
        if oid in seen:
            raise IRValidationError(f"duplicate physical occurrence in layout: {oid}")
        seen.add(oid)
        regions = []
        for location in rows or candidate_locations:
            for region in location.get("regions", []):
                entry = {"page": int(region["page"]), "bbox": list(region["rect"])}
                if entry not in regions:
                    regions.append(entry)
        if not regions:
            regions = [{"page": int(block.get("page", 1)), "bbox": list(block.get("rect", [0] * 4))}
                       for block in members]
        note_kind = next((block.get("note_kind") for block in members
                          if block.get("note_kind") in {"figure_note", "table_note"}), None)
        kind = note_kind or ("caption" if members[0].get("kind") == "caption" else "body")
        first = parts[0] if parts else {}
        font_style = dict(first.get("font_style") or {})
        font_style.setdefault("serif", not bool(first.get("fixed")))
        font_style.setdefault("sans", bool(first.get("fixed")))
        font_style.setdefault("mono", bool(first.get("fixed")))
        font_style.setdefault("bold", bool(first.get("bold")))
        font_style.setdefault("italic", bool(first.get("italic")))
        font_style.setdefault("source_font_sha256", None)
        segments.append({"schema_version": SCHEMA_VERSION, "document_sha256": document_sha256,
                         "segment_id": segment_id(source), "occurrence_id": oid,
                         "paperlocale_segment_id": upstream_id, "identity_source": identity_source,
                         "kind": kind, "source": source,
                         "locations": [{**region, "frame_id": oid} for region in regions],
                         "protected_objects": [], "font_style": font_style,
                         "glossary_version": glossary_version})

    for block_id, block in blocks.items():
        if block_id not in grouped_blocks:
            if block.get("kind") in {"body", "caption"}:
                raise IRValidationError(f"eligible block is not assigned to a logical unit: {block_id}")
            preserve(block, block.get("preserve_reason") or "not_eligible_segment")

    translations = []
    for segment in segments:
        upstream = translation_by_id.get(segment["paperlocale_segment_id"])
        if upstream is None:
            upstream = translation_by_segment.get(segment["segment_id"])
        if upstream is None:
            upstream = translation_by_source.get(segment["source"])
        if upstream is None:
            continue
        provider = upstream.get("provider") or {}
        requested = provider.get("model") if isinstance(provider, dict) else None
        provenance = upstream.get("v5_provenance") or {}
        actual = provenance.get("actual_model")
        flags = list(provenance.get("quality_flags") or [])
        if actual is None:
            flags.append("model_unverified")
        translations.append({"schema_version": SCHEMA_VERSION, "document_sha256": document_sha256,
                             "occurrence_id": segment["occurrence_id"],
                             "segment_id": segment["segment_id"], "target": upstream["target"],
                             "provider": provider.get("provider", "paperlocale")
                             if isinstance(provider, dict) else "paperlocale",
                             "requested_model": requested or provenance.get("requested_model") or "unrecorded",
                             "actual_model": actual,
                             "route_reason": provenance.get("route_reason", "upstream_evidence"),
                             "validation_status": "passed",
                             "quality_flags": sorted(set(flags)),
                             "translation_sha256": hashlib.sha256(upstream["target"].encode()).hexdigest(),
                             "updated_at": upstream.get("updated_at") or datetime.now(timezone.utc).isoformat(),
                             "v5_provenance": provenance})
    if source_pages is not None:
        for segment in segments:
            if any(loc["page"] > source_pages for loc in segment["locations"]):
                raise IRValidationError("segment location exceeds source page count")
    return CanonicalDocument(document_sha256, segments, translations, preserved, glossary_version)
