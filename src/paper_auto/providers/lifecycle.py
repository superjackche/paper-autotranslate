"""Pure model lifecycle decisions, redo planning, and flagged scientific review.

These services contain no database, queue, dispatch or publication side
effects. They return evidence-rich decisions for the API, coordinator and job
runner to persist and execute.
"""
from __future__ import annotations

import hashlib
import inspect
import os
from dataclasses import dataclass
from typing import Callable, Iterable

from ..ir import CanonicalDocument, IRValidationError
from ..quality.gate import has_valid_review_evidence, preserved_verbatim
from .index import (
    IndexModelPolicy,
    PolicyError,
    ReviewBudget,
    ReviewRejected,
    ReviewRequest,
    ReviewResponse,
    is_preferred_model,
    redo_delay_seconds,
)
from .memory import MemoryContext
from .stepfun import StepFunReviewer

TRANSLATABLE_KINDS = frozenset({"body", "caption", "table_note", "figure_note"})


@dataclass(frozen=True)
class RedoDecision:
    eligible: bool
    reason: str
    delay_seconds: int
    missing_occurrences: tuple[str, ...] = ()
    non_preferred_occurrences: tuple[str, ...] = ()
    invalid_occurrences: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "eligible": self.eligible, "reason": self.reason,
            "delay_seconds": self.delay_seconds,
            "missing_occurrences": list(self.missing_occurrences),
            "non_preferred_occurrences": list(self.non_preferred_occurrences),
            "invalid_occurrences": list(self.invalid_occurrences),
        }


def redo_decision(
    translations: Iterable[dict], policy: IndexModelPolicy, *,
    segment_ids: Iterable[str] | None = None, generation: int = 1,
) -> RedoDecision:
    """Require complete, passed, per-occurrence preferred-model evidence.

    Historical empty/unknown evidence is not proof that a preferred model ran.
    When ``segment_ids`` is supplied it is the authoritative complete eligible
    set and catches missing rows in addition to incomplete model evidence.
    """
    rows = list(translations)
    required = set(segment_ids) if segment_ids is not None else None
    by_segment: dict[str, list[dict]] = {}
    for row in rows:
        by_segment.setdefault(str(row.get("segment_id") or row.get("occurrence_id") or ""), []).append(row)
    missing = tuple(sorted(key for key in (required if required is not None else by_segment)
                           if key not in by_segment))
    non_preferred: list[str] = []
    invalid: list[str] = []
    for key, occurrences in sorted(by_segment.items()):
        for row in occurrences:
            actual = row.get("actual_model")
            if not actual or not is_preferred_model(actual, policy):
                non_preferred.append(str(row.get("occurrence_id") or key))
            if (row.get("validation_status") != "passed"
                    or "model_unverified" in (row.get("quality_flags") or [])):
                invalid.append(str(row.get("occurrence_id") or key))
    eligible = bool(rows) and not missing and not non_preferred and not invalid
    if eligible:
        reason = "preferred_evidence_complete"
    elif missing:
        reason = "translation_evidence_missing"
    elif not any(row.get("actual_model") for row in rows):
        reason = "model_unverified"
    elif non_preferred and invalid:
        reason = "model_unverified"
    elif non_preferred:
        reason = "non_preferred_model"
    else:
        reason = "translation_validation_failed"
    return RedoDecision(eligible, reason, redo_delay_seconds(generation), missing,
                        tuple(non_preferred), tuple(invalid))


def scan_migrated_models(enabled: bool = True) -> dict:
    """Return the conservative migration policy without inspecting private data."""
    return {
        "scan_legacy_models": bool(enabled),
        "explicit_non_preferred_creates_redo": True,
        "unknown_models": "model_unverified",
        "unknown_models_create_redo": False,
        "unknown_models_mark_for_review": True,
    }


def probe_preferred_availability(provider, policy: IndexModelPolicy | None = None) -> dict:
    """Probe the current preferred route through IndexProvider's live catalog.

    This does not send a chat request and therefore does not manufacture model
    evidence. Catalog ambiguity remains an error rather than an arbitrary pick.
    """
    policy = policy or provider.policy
    try:
        route = provider.route("primary")
    except PolicyError as error:
        return {"available": False, "model": None, "reason": str(error)}
    if route is None:
        return {"available": False, "model": None, "reason": "primary_unavailable"}
    return {
        "available": route.role == "preferred" and not route.degraded,
        "model": route.model if route.role == "preferred" else None,
        "reason": "preferred_available" if route.role == "preferred" else "primary_unavailable",
    }


def prepare_redo_layout(
    source: CanonicalDocument, previous: CanonicalDocument, *,
    model_policy: str = "primary",
) -> CanonicalDocument:
    """Clone same-source passed translations for relayout without model calls.

    Re-layout uses a new rendering profile and never consumes stale geometry.
    Every previous occurrence and segment identity must still exist; repeated
    physical paragraphs may not be collapsed to a single translation.
    """
    if source.document_sha256 != previous.document_sha256:
        raise IRValidationError("redo_layout_source_sha_mismatch")
    source.validate()
    previous.validate()
    by_occurrence = {row["occurrence_id"]: row for row in previous.translations}
    previous_by_occurrence = {row["occurrence_id"]: row for row in previous.segments}
    source_by_occurrence = {row["occurrence_id"]: row for row in source.segments}
    reused = []
    for previous_row in previous.translations:
        occurrence = previous_row["occurrence_id"]
        segment = source_by_occurrence.get(occurrence)
        if segment is None or segment["kind"] not in TRANSLATABLE_KINDS:
            raise IRValidationError(f"redo_layout_previous_occurrence_missing:{occurrence}")
        if (previous_row["document_sha256"] != source.document_sha256
                or previous_row["segment_id"] != segment["segment_id"]):
            raise IRValidationError(f"redo_layout_segment_mismatch:{occurrence}")
    for segment in source.segments:
        if segment["kind"] not in TRANSLATABLE_KINDS:
            continue
        previous_row = by_occurrence.get(segment["occurrence_id"])
        previous_segment = previous_by_occurrence.get(segment["occurrence_id"])
        if previous_row is None:
            raise IRValidationError(f"redo_layout_translation_missing:{segment['occurrence_id']}")
        if (previous_segment is None or previous_row["document_sha256"] != source.document_sha256
                or previous_row["segment_id"] != segment["segment_id"]
                or previous_segment["segment_id"] != segment["segment_id"]):
            raise IRValidationError(f"redo_layout_segment_mismatch:{segment['occurrence_id']}")
        if previous_row["validation_status"] != "passed":
            raise IRValidationError(f"redo_layout_translation_not_passed:{segment['occurrence_id']}")
        reused.append({**previous_row, "document_sha256": source.document_sha256,
                       "route_reason": "redo_layout_translation_reused"})
    return CanonicalDocument(
        source.document_sha256, source.segments, reused, list(source.preserved_blocks),
        source.glossary_version,
        {**source.metadata, "mode": "redo-layout", "model_policy": model_policy,
         "translation_reuse": "canonical_same_source", "translation_calls_required": False},
    )


def prepare_redo_translation(
    source: CanonicalDocument, memory, *,
    policy: IndexModelPolicy, mode: str = "primary",
) -> CanonicalDocument:
    """Plan a new translation profile, upgrading degraded drafts via preferred.

    Ordinary passed TM entries can be reused. Degraded drafts are not copied
    as completed translations; their segment IDs identify the upstream work.
    The returned document contains source segments only, ready for the normal
    translation/checkpoint workflow.
    """
    source.validate()
    if mode not in {"primary", "quality", "preview"}:
        raise PolicyError("unknown_model_policy")
    for segment in source.segments:
        if segment["kind"] not in TRANSLATABLE_KINDS:
            continue
        plan = memory.plan(MemoryContext(source.document_sha256,
                                        domain_sha256=memory_domain_sha(source)),
                           segment["segment_id"], policy=policy, mode="redo-translation")
        if plan.state not in {"passed", "degraded_draft", "miss"}:
            raise IRValidationError("invalid translation-memory plan")
    return CanonicalDocument(
        source.document_sha256, source.segments, [], list(source.preserved_blocks),
        source.glossary_version,
        {**source.metadata, "mode": "redo-translation", "model_policy": mode,
         "translation_reuse": "passed_only", "degraded_drafts_require_preferred": True,
         "translation_calls_required": True},
    )


def memory_domain_sha(document: CanonicalDocument) -> str:
    """Explicit domain binding for redo plans; no path or network discovery."""
    value = document.metadata.get("domain_sha256", document.glossary_version)
    return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class ReviewOutcome:
    status: str
    translations: tuple[dict, ...]
    responses: tuple[dict, ...]
    budget: ReviewBudget

    def raise_if_blocked(self) -> None:
        if self.status != "passed":
            raise ReviewRejected(self.status)


def review_flagged(
    translations: Iterable[dict], segments: Iterable[dict], reviewer: StepFunReviewer,
    validator: Callable[[str], list[str]], *, budget: ReviewBudget | None = None,
    emit: Callable[[str, dict], None] | None = None,
) -> ReviewOutcome:
    """Review only flagged eligible segments, once each, within fixed budgets.

    ``validator`` must validate a revised target against its source and return
    an error list. Rejections and failed revise revalidation raise
    ``ReviewRejected``; budget exhaustion returns ``manual_review`` and cannot
    become an automatic pass. Every response is emitted before it is returned.
    """
    budget = budget or ReviewBudget(maximum_segments=40, maximum_characters=12000)
    max_seg_cap = int(os.environ.get("PAPER_AUTO_REVIEW_MAX_SEGMENTS", "200"))
    max_char_cap = int(os.environ.get("PAPER_AUTO_REVIEW_MAX_CHARACTERS", "120000"))
    if budget.maximum_segments > max_seg_cap:
        budget.maximum_segments = max_seg_cap
    if budget.maximum_characters > max_char_cap:
        budget.maximum_characters = max_char_cap
    by_occurrence = {row["occurrence_id"]: row for row in segments}
    rows = []
    responses = []
    reviewed_by_segment: dict[str, tuple[ReviewRequest, ReviewResponse]] = {}
    blocked: str | None = None

    def source_for(row):
        segment = by_occurrence.get(row.get("occurrence_id"))
        return "" if segment is None else segment["source"]

    source_bound_validator = None
    try:
        if len(inspect.signature(validator).parameters) >= 2:
            source_bound_validator = validator
    except (TypeError, ValueError):
        pass
    from concurrent.futures import ThreadPoolExecutor

    originals = list(translations)
    # Pre-plan unique eligible requests within budget so independent segments can be reviewed concurrently.
    planned_requests: dict[str, tuple[ReviewRequest, dict]] = {}
    planned_reviewed = set(budget.reviewed)
    planned_chars = budget.characters
    for original in originals:
        segment = by_occurrence.get(original.get("occurrence_id"))
        flags = list(original.get("quality_flags") or [])
        if segment is None or segment["kind"] not in TRANSLATABLE_KINDS or not flags:
            continue
        if has_valid_review_evidence(original) or preserved_verbatim(segment, original):
            continue
        req = ReviewRequest(original.get("segment_id") or segment["segment_id"],
                            segment["source"], original["target"], flags)
        if req.segment_id in planned_requests:
            continue
        if req.segment_id in planned_reviewed:
            continue
        if (len(planned_reviewed) >= budget.maximum_segments
                or planned_chars + len(req.source) > budget.maximum_characters):
            continue
        planned_reviewed.add(req.segment_id)
        planned_chars += len(req.source)
        planned_requests[req.segment_id] = (req, original)

    max_review_workers = max(1, int(os.environ.get("PAPER_AUTO_REVIEW_WORKERS", "6")))
    prefetched: dict[str, tuple[ReviewResponse | None, Exception | None]] = {}
    if len(planned_requests) > 1 and max_review_workers > 1:
        def _run_one(item: tuple[ReviewRequest, dict]) -> tuple[ReviewResponse | None, Exception | None]:
            req, orig = item
            rb = ReviewBudget(maximum_segments=1,
                              maximum_characters=max(budget.maximum_characters, len(req.source)),
                              reviewed=set())
            try:
                res = reviewer.review_or_block(
                    req, rb,
                    (lambda target, o=orig: source_bound_validator(target, source_for(o)))
                    if source_bound_validator else validator)
                return res, None
            except Exception as exc:
                return None, exc

        with ThreadPoolExecutor(max_workers=min(max_review_workers, len(planned_requests))) as pool:
            futs = {sid: pool.submit(_run_one, item) for sid, item in planned_requests.items()}
            for sid, fut in futs.items():
                prefetched[sid] = fut.result()

    for original in originals:
        row = dict(original)
        segment = by_occurrence.get(row.get("occurrence_id"))
        flags = list(row.get("quality_flags") or [])
        if segment is None or segment["kind"] not in TRANSLATABLE_KINDS or not flags:
            rows.append(row)
            continue
        if has_valid_review_evidence(row) or preserved_verbatim(segment, row):
            rows.append(row)
            continue
        request = ReviewRequest(row.get("segment_id") or segment["segment_id"],
                                segment["source"], row["target"], flags)
        review_budget = ReviewBudget(maximum_segments=1,
                                     maximum_characters=max(budget.maximum_characters, len(request.source)),
                                     reviewed=set())
        cached = reviewed_by_segment.get(request.segment_id)
        if cached is not None:
            previous, response = cached
            if (previous.source, previous.target, previous.errors) != (
                request.source, request.target, request.errors
            ):
                raise ReviewRejected("review_input_conflict")
        else:
            if request.segment_id in budget.reviewed:
                raise ReviewRejected("segment_already_reviewed")
            if (len(budget.reviewed) >= budget.maximum_segments
                    or budget.characters + len(request.source) > budget.maximum_characters):
                blocked = "review_budget_exceeded"
                if emit:
                    emit("review", {"occurrence_id": row["occurrence_id"],
                                    "status": "manual_review", "reason": blocked})
                rows.append({**row, "validation_status": "manual_review",
                             "quality_flags": sorted(set(flags + ["manual_review"]))})
                continue
            try:
                if request.segment_id in prefetched:
                    pref_res, pref_err = prefetched[request.segment_id]
                    if pref_err is not None:
                        raise pref_err
                    response = pref_res
                else:
                    response = reviewer.review_or_block(
                        request, review_budget,
                        (lambda target: source_bound_validator(target, source_for(original)))
                        if source_bound_validator else validator)
                budget.reviewed.add(request.segment_id)
                budget.characters += len(request.source)
                reviewed_by_segment[request.segment_id] = (request, response)
            except PolicyError as error:
                if str(error) == "review_budget_exceeded":
                    blocked = str(error)
                    if emit:
                        emit("review", {"occurrence_id": row["occurrence_id"],
                                        "status": "manual_review", "reason": blocked})
                    rows.append({**row, "validation_status": "manual_review",
                                 "quality_flags": sorted(set(flags + ["manual_review"]))})
                    continue
                raise
            except ReviewRejected as error:
                if emit:
                    emit("review", {"occurrence_id": row["occurrence_id"], "status": "rejected",
                                    "reason": str(error)})
                raise
        evidence = {
            "segment_id": response.segment_id, "provider": "stepfun",
            "occurrence_id": row["occurrence_id"],
            "requested_model": reviewer.model, "actual_model": response.actual_model,
            "decision": response.decision, "issues": response.issues,
            "latency_ms": 0 if cached else response.latency_ms,
            "status": "succeeded" if response.actual_model else "model_unverified",
            **({"normalization": response.normalization}
               if response.normalization is not None else {}),
        }
        if emit:
            emit("review", evidence)
        responses.append(evidence)
        if response.decision == "revise":
            row["target"] = response.target
            row["translation_sha256"] = hashlib.sha256(response.target.encode()).hexdigest()
        row["validation_status"] = "passed"
        row["quality_flags"] = sorted(set(flags) - {"review_required"})
        row["route_reason"] = "stepfun_" + response.decision
        row["v5_provenance"] = {**(row.get("v5_provenance") or {}), "review_evidence": evidence}
        if response.actual_model:
            row["actual_model"] = response.actual_model
            row["provider"] = "stepfun"
            row["requested_model"] = reviewer.model
            row["quality_flags"] = sorted(set(row["quality_flags"]) - {"model_unverified"})
        else:
            row["quality_flags"] = sorted(set(row["quality_flags"]) - {"model_unverified"})
            row["v5_provenance"]["review_model_unverified"] = True
        rows.append(row)
    return ReviewOutcome("manual_review" if blocked else "passed", tuple(rows),
                         tuple(responses), budget)
