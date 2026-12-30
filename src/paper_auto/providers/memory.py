"""Source-bound translation memory and upstream-provider wrappers.

Memory is scoped by source SHA, language pair and domain content. Only passed
entries can be published directly. A degraded entry is a draft: it can seed a
request to the current preferred route, but it must be revalidated and can
never become a passed publication result by itself.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from ..ir import IRValidationError, segment_id
from .index import (
    IndexModelPolicy,
    PolicyError,
    Translation,
    atomic_json,
    is_preferred_model,
    utc_now,
)

DEGRADED_FLAGS = frozenset({
    "degraded_model", "model_unverified", "preview_model", "review_required",
})
LANGUAGE_KEYS = ("source_language", "target_language")
ENTRY_KEYS = ("segment_id", "target", "provider", "actual_model", "validation_status")


@dataclass(frozen=True)
class MemoryContext:
    source_sha256: str
    source_language: str = "en"
    target_language: str = "zh-CN"
    domain_sha256: str = ""


@dataclass(frozen=True)
class LookupResult:
    state: str
    entry: dict | None = None

    @property
    def hit(self) -> bool:
        return self.state != "miss"


class TranslationMemory:
    """One immutable-bundle JSON file per source SHA, replaced atomically."""

    def __init__(self, root: Path | str):
        self.root = Path(root)

    def path(self, source_sha256: str) -> Path:
        if (not isinstance(source_sha256, str) or len(source_sha256) != 64
                or any(char not in "0123456789abcdef" for char in source_sha256)):
            raise IRValidationError("invalid translation-memory source SHA")
        return self.root / f"{source_sha256}.json"

    def load(self, source_sha256: str) -> dict:
        path = self.path(source_sha256)
        if not path.exists():
            return {
                "schema_version": "1.0", "source_sha256": source_sha256,
                "source_language": "en", "target_language": "zh-CN",
                "domain_sha256": "", "entries": [],
            }
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as error:
            raise IRValidationError("translation memory is unreadable") from error
        if (not isinstance(value, dict) or value.get("schema_version") != "1.0"
                or value.get("source_sha256") != source_sha256
                or not isinstance(value.get("entries"), list)):
            raise IRValidationError("invalid translation-memory document")
        return value

    def lookup(
        self,
        source_sha256: str,
        segment: str,
        *,
        source_language: str = "en",
        target_language: str = "zh-CN",
        domain_sha256: str = "",
        policy: IndexModelPolicy | None = None,
        mode: str = "quality",
    ) -> LookupResult:
        context = MemoryContext(source_sha256, source_language, target_language, domain_sha256)
        return self.lookup_context(context, segment, policy=policy, mode=mode)

    def lookup_context(
        self, context: MemoryContext, segment: str, *,
        policy: IndexModelPolicy | None = None, mode: str = "quality",
    ) -> LookupResult:
        document = self.load(context.source_sha256)
        if any(document.get(key) != getattr(context, key) for key in LANGUAGE_KEYS) or (
            document.get("domain_sha256", "") != context.domain_sha256
        ):
            return LookupResult("miss")
        # Accept either a canonical segment hash or the original source text;
        # never re-segment with different whitespace normalization.
        requested_id = segment if (len(segment) == 64 and all(
            char in "0123456789abcdef" for char in segment)) else segment_id(segment)
        matches = [entry for entry in document["entries"]
                   if isinstance(entry, dict) and entry.get("segment_id") == requested_id]
        if not matches:
            return LookupResult("miss")
        if len(matches) != 1:
            raise IRValidationError("duplicate translation-memory segment")
        entry = matches[0]
        if (entry.get("validation_status") != "passed" or not entry.get("target")
                or hashlib.sha256(entry["target"].encode()).hexdigest() != entry.get("translation_sha256")):
            return LookupResult("miss")
        flags = set(entry.get("quality_flags") or [])
        draft = bool(flags & DEGRADED_FLAGS) or not entry.get("actual_model")
        if draft:
            if mode == "redo-translation":
                # Upgrade work must reach the current preferred route, even if
                # the old draft happens to have used that model's display name.
                return LookupResult("degraded_draft", dict(entry))
            return LookupResult("miss")
        return LookupResult("passed", dict(entry))

    def plan(
        self, context: MemoryContext, segment: str, *,
        policy: IndexModelPolicy, mode: str = "quality",
    ) -> LookupResult:
        """Classify work, retaining degraded drafts for the preferred upgrade."""
        result = self.lookup_context(context, segment, policy=policy, mode=mode)
        if mode == "redo-translation":
            return result
        if result.state == "miss":
            degraded = self.lookup_context(context, segment, policy=policy, mode="redo-translation")
            if degraded.state == "degraded_draft":
                if mode == "quality" and is_preferred_model(degraded.entry.get("actual_model"), policy):
                    return degraded
                return LookupResult("miss")
        return result

    def entries(self, source_sha256: str, *, source_language: str = "en",
                target_language: str = "zh-CN", domain_sha256: str = "") -> list[dict]:
        context = MemoryContext(source_sha256, source_language, target_language, domain_sha256)
        document = self.load(source_sha256)
        if (any(document.get(key) != getattr(context, key) for key in LANGUAGE_KEYS)
                or document.get("domain_sha256", "") != context.domain_sha256):
            return []
        return [dict(entry) for entry in document["entries"]
                if self.lookup_context(context, entry["segment_id"]).state == "passed"]

    def upsert(self, context: MemoryContext, entries: Iterable[dict], *, updated_at: str | None = None) -> dict:
        """Merge validated rows using a unique temporary file and atomic rename."""
        rows = list(entries)
        document = self.load(context.source_sha256)
        if not context.source_language or not context.target_language:
            raise IRValidationError("translation-memory languages are required")
        if document["entries"]:
            if (any(document.get(key) != getattr(context, key) for key in LANGUAGE_KEYS)
                    or document.get("domain_sha256", "") != context.domain_sha256):
                raise IRValidationError("translation-memory language/domain mismatch")
        else:
            document.update({key: getattr(context, key) for key in LANGUAGE_KEYS})
            document["domain_sha256"] = context.domain_sha256
        by_id = {entry.get("segment_id"): entry for entry in document["entries"]
                 if isinstance(entry, dict)}
        stamp = updated_at or utc_now()
        for row in rows:
            if not isinstance(row, dict) or not row.get("segment_id") or "target" not in row:
                raise IRValidationError("invalid translation-memory entry")
            entry = {key: row.get(key) for key in ENTRY_KEYS if key in row}
            entry.update({
                "validation_status": row.get("validation_status", "failed"),
                "quality_flags": list(row.get("quality_flags") or []),
                "v5_provenance": row.get("v5_provenance") or {},
                "updated_at": row.get("updated_at") or stamp,
                "translation_sha256": row.get("translation_sha256") or hashlib.sha256(
                    entry["target"].encode()).hexdigest(),
            })
            if (not entry.get("provider") or entry.get("validation_status") not in {
                "passed", "failed", "manual_review",
            } or entry["translation_sha256"] != hashlib.sha256(entry["target"].encode()).hexdigest()):
                raise IRValidationError("invalid translation-memory evidence")
            by_id[entry["segment_id"]] = entry
        document["entries"] = [by_id[key] for key in sorted(by_id)]
        self._atomic_write(document)
        return document

    def _atomic_write(self, document: dict) -> None:
        path = self.path(document["source_sha256"])
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(document, stream, sort_keys=True, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(temporary).unlink(missing_ok=True)


def translation_memory_event(segment: str, result: LookupResult, *, batch_id: str,
                             created_at: str | None = None) -> dict:
    """Evidence for a cache hit; a draft is explicitly not a passed hit."""
    entry = result.entry or {}
    status = {"passed": "tm_hit", "degraded_draft": "tm_draft"}.get(result.state, "miss")
    return {
        "schema_version": "1.0", "batch_id": batch_id, "provider": "translation-memory",
        "status": status, "occurrence_id": segment, "segment_id": entry.get("segment_id") or segment,
        "requested_model": entry.get("actual_model"), "actual_model": entry.get("actual_model"),
        "route_reason": {"passed": "tm_hit", "degraded_draft": "degraded_tm_draft"}.get(
            result.state, "tm_miss"),
        "target": entry.get("target"), "quality_flags": list(entry.get("quality_flags") or []),
        "created_at": created_at or utc_now(),
    }


def _segment_for(segment: Any) -> tuple[str, str]:
    source = getattr(segment, "source", None)
    identifier = getattr(segment, "segment_id", None) or getattr(segment, "id", None)
    if not isinstance(source, str) or not isinstance(identifier, str) or not identifier:
        raise PolicyError("invalid_segment")
    if identifier != segment_id(source):
        raise PolicyError("segment_source_identity_mismatch")
    return identifier, source


def _context_for(segment: Any, fallback: MemoryContext) -> MemoryContext:
    values = {key: getattr(segment, key, None) or getattr(fallback, key) for key in (
        "source_sha256", "source_language", "target_language", "domain_sha256",
    )}
    return MemoryContext(**values)


class TranslationMemoryProvider:
    """Wrap an IndexProvider with TM hits and explicit evidence before returns.

    Passed hits do not call upstream. A degraded draft is returned to the
    upstream provider as optional context and is never silently published.
    Actual IndexProvider model-events remain authoritative for upstream rows;
    this wrapper writes one fsynced sidecar first for both hit and miss batches.
    """

    def __init__(self, provider, memory: TranslationMemory, context: MemoryContext,
                 *, policy: IndexModelPolicy | None = None, mode: str = "quality",
                 work_dir: Path | None = None):
        self.provider = provider
        self.memory = memory
        self.context = context
        self.policy = policy or provider.policy
        self.mode = mode
        self.work_dir = Path(work_dir) if work_dir else getattr(provider, "work_dir", None)

    def translate(self, segments: Iterable, context=None) -> list[Translation]:
        from uuid import uuid4

        segments = list(segments)
        if not segments:
            return []
        batch_id = uuid4().hex
        lookups = []
        for segment in segments:
            identifier, _source = _segment_for(segment)
            lookups.append(self.memory.plan(
                _context_for(segment, self.context), identifier,
                policy=self.policy, mode=self.mode,
            ))
        events = [translation_memory_event(
            getattr(segment, "occurrence_id", None) or getattr(segment, "segment_id", None) or segment.id,
            lookup, batch_id=batch_id,
        ) for segment, lookup in zip(segments, lookups, strict=True)]
        atomic_json(self.work_dir / "model-events" / f"{batch_id}.json", {
            "schema_version": "1.0", "batch_id": batch_id,
            "status": "succeeded" if all(row["status"] == "tm_hit" for row in events) else "mixed",
            "provider": "translation-memory", "occurrences": events,
            "created_at": utc_now(),
        }) if self.work_dir else None
        results = [Translation(identifier, lookup.entry["target"], lookup.entry)
                   if lookup.state == "passed" else None
                   for (identifier, _source), lookup in zip(
                       [_segment_for(segment) for segment in segments], lookups, strict=True)]
        misses = [(segment, lookup) for segment, lookup, result in zip(segments, lookups, results, strict=True)
                  if result is None]
        if misses:
            from copy import copy
            from types import SimpleNamespace

            delegate_context = copy(context) if context is not None else SimpleNamespace()
            # The wrapper's mode is the job's original policy. PaperLocale's
            # upstream TranslationContext has no model_policy, so reconstruct
            # it without losing the remaining upstream context.
            object.__setattr__(delegate_context, "model_policy", self.mode)
            object.__setattr__(delegate_context, "draft_translations", {
                identifier: lookup.entry for (identifier, _source), lookup in (
                    (_segment_for(segment), lookup) for segment, lookup in misses
                ) if lookup.state == "degraded_draft"
            })
            translated = self.provider.translate([segment for segment, _lookup in misses],
                                                 delegate_context)
            if len(translated) != len(misses):
                raise PolicyError("translation_provider_result_count_mismatch")
            positions = {id(segment): index for index, segment in enumerate(segments)}
            for (segment, _lookup), result in zip(misses, translated, strict=True):
                results[positions[id(segment)]] = result
        return [result for result in results if result is not None]

    def provenance(self) -> str:
        return "translation-memory+index"

    def close(self) -> None:
        self.provider.close()
