from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from types import SimpleNamespace

import httpx
import pytest

from paper_auto.ir import (
    CanonicalDocument,
    IRValidationError,
    occurrence_id,
    read_jsonl,
    segment_id,
)
from paper_auto.providers.index import (
    IndexModelPolicy,
    IndexProvider,
    PolicyError,
    ReviewBudget,
    ReviewRejected,
    ReviewResponse,
)
from paper_auto.providers.lifecycle import (
    prepare_redo_layout,
    prepare_redo_translation,
    probe_preferred_availability,
    redo_decision,
    review_flagged,
    scan_migrated_models,
)
from paper_auto.providers.memory import (
    MemoryContext,
    TranslationMemory,
    TranslationMemoryProvider,
)
from paper_auto.quality.scientific import check_scientific

POLICY = IndexModelPolicy(
    model_family="Fixture-Translate", preferred_size_b=35, fallback_sizes_b=[9],
    preview_sizes_b=[9, 2], preferred_model_id="Fixture-Translate-35B-A3B",
)
PREFERRED = POLICY.preferred_model_id
FALLBACK = "Fixture-Translate-9B"
SOURCE_SHA = "a" * 64
DOMAIN = "b" * 64
SOURCE = "Energy is 12 MeV."
SEGMENT_ID = segment_id(SOURCE)
TARGET = "能量为 12 MeV。"
OCCURRENCE = occurrence_id(SOURCE_SHA, [[1, 10.0, 20.0, 65]])


def translation(**values):
    row = {
        "schema_version": "1.0", "document_sha256": SOURCE_SHA,
        "occurrence_id": OCCURRENCE, "segment_id": SEGMENT_ID, "target": TARGET,
        "provider": "index", "requested_model": PREFERRED, "actual_model": PREFERRED,
        "route_reason": "preferred_available", "validation_status": "passed",
        "quality_flags": [], "translation_sha256": hashlib.sha256(TARGET.encode()).hexdigest(),
        "updated_at": "2026-12-05T00:00:00+00:00",
    }
    row.update(values)
    return row


def segment(**values):
    row = {
        "schema_version": "1.0", "document_sha256": SOURCE_SHA,
        "segment_id": SEGMENT_ID, "occurrence_id": OCCURRENCE, "kind": "body",
        "source": SOURCE, "locations": [{"page": 1, "bbox": [10, 20, 100, 40],
                                        "frame_id": OCCURRENCE}],
        "protected_objects": [], "font_style": {}, "glossary_version": DOMAIN,
    }
    row.update(values)
    return row


def document(translations=None, segments=None, source_sha256=SOURCE_SHA, **metadata):
    selected_segments = segments if segments is not None else [segment(document_sha256=source_sha256)]
    selected_translations = (translations if translations is not None
                             else [translation(document_sha256=source_sha256)])
    return CanonicalDocument(
        source_sha256, selected_segments, selected_translations, [],
        DOMAIN, {"domain_sha256": DOMAIN, **metadata},
    )


def memory_entry(**values):
    row = {
        "segment_id": SEGMENT_ID, "target": TARGET, "provider": "index",
        "actual_model": PREFERRED, "validation_status": "passed", "quality_flags": [],
    }
    row.update(values)
    return row


def memory(tmp_path):
    return TranslationMemory(tmp_path / "tm")


def lookup(store, **values):
    return store.lookup_context(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                                SEGMENT_ID, policy=POLICY, **values)


def test_passed_tm_hit_and_miss(tmp_path):
    store = memory(tmp_path)
    assert lookup(store).state == "miss"
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN), [memory_entry()])
    hit = lookup(store)
    assert hit.state == "passed"
    assert hit.entry["target"] == TARGET
    assert store.lookup_context(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                                segment_id("different")).state == "miss"
    saved = json.loads((tmp_path / "tm" / f"{SOURCE_SHA}.json").read_text())
    assert saved["source_sha256"] == SOURCE_SHA
    assert saved["domain_sha256"] == DOMAIN


def test_language_and_domain_scoping(tmp_path):
    store = memory(tmp_path)
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN), [memory_entry()])
    for context in (
        MemoryContext(SOURCE_SHA, source_language="fr", domain_sha256=DOMAIN),
        MemoryContext(SOURCE_SHA, target_language="en", domain_sha256=DOMAIN),
        MemoryContext(SOURCE_SHA, domain_sha256="c" * 64),
    ):
        assert store.lookup_context(context, SEGMENT_ID, policy=POLICY).state == "miss"
    with pytest.raises(IRValidationError, match="language/domain"):
        store.upsert(MemoryContext(SOURCE_SHA, source_language="fr", domain_sha256=DOMAIN),
                     [memory_entry()])


def test_degraded_tm_is_draft_and_redo_upgrade_never_passes_it(tmp_path):
    store = memory(tmp_path)
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                 [memory_entry(actual_model=FALLBACK, quality_flags=["degraded_model"])])
    assert lookup(store).state == "miss"
    assert lookup(store, mode="redo-translation").state == "degraded_draft"
    assert store.plan(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN), SEGMENT_ID,
                      policy=POLICY).state == "miss"
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                 [memory_entry(actual_model=PREFERRED, quality_flags=["review_required"])])
    assert store.plan(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN), SEGMENT_ID,
                      policy=POLICY).state == "degraded_draft"
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                 [memory_entry(actual_model=None, quality_flags=["model_unverified"])])
    assert lookup(store, mode="redo-translation").state == "degraded_draft"


def test_memory_write_is_atomic_and_validates_source_scope(tmp_path, monkeypatch):
    store = memory(tmp_path)
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN), [memory_entry()])
    before = store.path(SOURCE_SHA).read_bytes()

    def fail_replace(*_):
        raise OSError("fixture rename failure")

    monkeypatch.setattr("paper_auto.providers.memory.os.replace", fail_replace)
    with pytest.raises(OSError, match="rename"):
        store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                     [memory_entry(target="changed")])
    assert store.path(SOURCE_SHA).read_bytes() == before
    with pytest.raises(IRValidationError, match="source SHA"):
        store.load("../escape")
    corrupt = tmp_path / "bad"
    corrupt.mkdir()
    (corrupt / f"{SOURCE_SHA}.json").write_text("{bad")
    with pytest.raises(IRValidationError, match="unreadable"):
        TranslationMemory(corrupt).load(SOURCE_SHA)


class CatalogClient:
    def __init__(self, models):
        self.models = models
        self.gets = 0
        self.posts = []

    def get(self, url, **kwargs):
        self.gets += 1
        return httpx.Response(200, request=httpx.Request("GET", url),
                              json={"data": [{"id": model, "type": "chat"} for model in self.models]})

    def post(self, url, **kwargs):
        self.posts.append(kwargs["json"])
        model = kwargs["json"]["model"]
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "model": model, "choices": [{"message": {"content": TARGET}}],
        })


class Delegate:
    def __init__(self, policy=POLICY):
        self.policy = policy
        self.calls = []

    def translate(self, segments, context=None):
        self.calls.append((list(segments), context))
        return [SimpleNamespace(id=item.id, target=TARGET,
                                provenance={"actual_model": FALLBACK, "quality_flags": ["degraded_model"]})
                for item in segments]

    def close(self):
        pass


def test_tm_provider_hit_mixed_events_and_no_upstream_for_hit(tmp_path):
    store = memory(tmp_path)
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN), [memory_entry()])
    delegate = Delegate()
    work = tmp_path / "work"
    wrapped = TranslationMemoryProvider(delegate, store, MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                                        work_dir=work)
    first = SimpleNamespace(id=SEGMENT_ID, occurrence_id=OCCURRENCE, source=SOURCE)
    result = wrapped.translate([first])
    assert result[0].target == TARGET
    assert delegate.calls == []
    events = list((work / "model-events").glob("*.json"))
    assert len(events) == 1
    event = json.loads(events[0].read_text())
    assert event["status"] == "succeeded"
    assert event["occurrences"][0]["status"] == "tm_hit"
    assert event["occurrences"][0]["provider"] == "translation-memory"

    second = SimpleNamespace(id=segment_id("new source"), occurrence_id="c" * 64, source="new source")
    mixed = wrapped.translate([first, second])
    assert [row.target for row in mixed] == [TARGET, TARGET]
    assert len(delegate.calls) == 1
    assert [item.id for item in delegate.calls[0][0]] == [second.id]
    events = [json.loads(path.read_text()) for path in (work / "model-events").glob("*.json")]
    mixed_event = next(row for row in events if row["status"] == "mixed")
    assert [row["status"] for row in mixed_event["occurrences"]] == ["tm_hit", "miss"]

def test_tm_provider_persists_hits_but_not_degraded_as_passed(tmp_path):
    store = memory(tmp_path)
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                 [memory_entry(actual_model=PREFERRED, quality_flags=["review_required"])])
    delegate = Delegate()
    wrapped = TranslationMemoryProvider(delegate, store, MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                                        work_dir=tmp_path / "work")
    item = SimpleNamespace(id=SEGMENT_ID, occurrence_id=OCCURRENCE, source=SOURCE)
    result = wrapped.translate([item])
    assert result[0].target == TARGET
    assert delegate.calls[0][1].draft_translations[SEGMENT_ID]["actual_model"] == PREFERRED
    assert lookup(store).state == "miss"
    events = list((tmp_path / "work" / "model-events").glob("*.json"))
    assert json.loads(events[0].read_text())["occurrences"][0]["status"] == "tm_draft"


def test_tm_provider_preserves_job_policy_with_mixed_rerun(tmp_path):
    store = memory(tmp_path)
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN), [memory_entry()])
    client = CatalogClient([PREFERRED])
    delegate = IndexProvider("http://bridge", POLICY, client=client, work_dir=tmp_path / "work")
    wrapped = TranslationMemoryProvider(delegate, store, MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                                        mode="primary", work_dir=tmp_path / "work")

    @dataclass(frozen=True)
    class UpstreamContext:
        source_language: str = "en"
        anchor_text: str = "anchor"

    hit = SimpleNamespace(id=SEGMENT_ID, occurrence_id=OCCURRENCE, source=SOURCE)
    miss = SimpleNamespace(id=segment_id("new source"), occurrence_id="c" * 64, source="new source")
    with delegate:
        first = wrapped.translate([hit, miss], UpstreamContext())
    assert [row.target for row in first] == [TARGET, TARGET]
    assert [row["model"] for row in client.posts] == [PREFERRED]
    events = [json.loads(path.read_text()) for path in (tmp_path / "work" / "model-events").glob("*.json")]
    delegate_event = next(row for row in events if row.get("status") == "succeeded")
    assert delegate_event["actual_model"] == [PREFERRED]
    assert delegate_event["occurrences"][0]["route_reason"] == "preferred_available"

    # Simulate the runtime persisting the returned row, then rerun the batch:
    # both entries are passed hits and no additional upstream call is made.
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN), [{
        **delegate_event["occurrences"][0], "segment_id": miss.id,
        "validation_status": "passed",
    }])
    with delegate:
        assert [row.target for row in wrapped.translate([hit, miss], UpstreamContext())] == [TARGET, TARGET]
    assert len(client.posts) == 1


def test_preferred_probe_uses_catalog_without_chat():
    client = CatalogClient([PREFERRED, FALLBACK])
    provider = IndexProvider("http://bridge", POLICY, client=client)
    with provider:
        decision = probe_preferred_availability(provider)
    assert decision == {"available": True, "model": PREFERRED, "reason": "preferred_available"}
    assert client.posts == []

    client = CatalogClient([FALLBACK])
    provider = IndexProvider("http://bridge", POLICY, client=client)
    with provider:
        assert probe_preferred_availability(provider)["available"] is False
    assert client.posts == []

    client = CatalogClient([PREFERRED, "Fixture-Translate-35B-Other"])
    provider = IndexProvider("http://bridge", POLICY.model_copy(update={"preferred_model_id": None}),
                             client=client)
    with provider:
        assert probe_preferred_availability(provider)["reason"] == "model_catalog_ambiguous"


def test_redo_requires_all_occurrences_and_fixed_delay():
    decision = redo_decision([translation()], POLICY, segment_ids=[SEGMENT_ID], generation=4)
    assert decision.eligible
    assert decision.delay_seconds == 480
    assert redo_decision([translation(actual_model=FALLBACK)], POLICY).reason == "non_preferred_model"
    assert redo_decision([translation(actual_model=None)], POLICY).reason == "model_unverified"
    assert redo_decision([], POLICY).eligible is False
    assert redo_decision([translation()], POLICY, segment_ids=[SEGMENT_ID, "missing"]).reason == (
        "translation_evidence_missing")
    assert redo_decision([translation(validation_status="manual_review")], POLICY).reason == (
        "translation_validation_failed")
    assert [redo_decision([translation()], POLICY, generation=n).delay_seconds
            for n in (0, 1, 2, 4, 5, 10)] == [60, 60, 120, 480, 900, 900]


def test_migration_unknown_models_are_marked_but_not_silently_retranslated():
    assert scan_migrated_models() == {
        "scan_legacy_models": True, "explicit_non_preferred_creates_redo": True,
        "unknown_models": "model_unverified", "unknown_models_create_redo": False,
        "unknown_models_mark_for_review": True,
    }


def test_redo_layout_reuses_canonical_occurrences_without_model_calls(tmp_path):
    previous = document()
    source = document(translations=[])
    plan = prepare_redo_layout(source, previous, model_policy="quality")
    assert plan.translations == [{**previous.translations[0],
                                  "route_reason": "redo_layout_translation_reused"}]
    assert plan.metadata["translation_calls_required"] is False
    plan.write(tmp_path)
    assert len(read_jsonl(tmp_path / "translations.jsonl")) == 1

    repeated = segment(occurrence_id="d" * 64,
                       locations=[{"page": 2, "bbox": [10, 20, 100, 40], "frame_id": "d" * 64}])
    previous_with_repeated = document(segments=[segment(), repeated], translations=[])
    with pytest.raises(IRValidationError, match="missing"):
        prepare_redo_layout(document(segments=[segment()], translations=[]), previous_with_repeated)
    repeated_source = document(segments=[segment(), repeated], translations=[])
    with pytest.raises(IRValidationError, match="missing"):
        prepare_redo_layout(repeated_source, previous)
    with pytest.raises(IRValidationError, match="source_sha"):
        prepare_redo_layout(document(source_sha256="f" * 64), previous)


def test_redo_translation_ignores_old_targets_and_plans_upgrade(tmp_path):
    store = memory(tmp_path)
    store.upsert(MemoryContext(SOURCE_SHA, domain_sha256=DOMAIN),
                 [memory_entry(actual_model=FALLBACK, quality_flags=["degraded_model"])])
    plan = prepare_redo_translation(document([translation(actual_model=FALLBACK)]), store,
                                    policy=POLICY, mode="primary")
    assert plan.translations == []
    assert plan.segments[0]["segment_id"] == SEGMENT_ID
    assert plan.metadata["degraded_drafts_require_preferred"] is True
    with pytest.raises(PolicyError, match="unknown_model_policy"):
        prepare_redo_translation(document(), store, policy=POLICY, mode="anything")


class Reviewer:
    model = "fixture-review"

    def __init__(self, decisions):
        self.decisions = decisions
        self.calls = []

    def review_or_block(self, request, budget, validator=None):
        budget.admit(request)
        self.calls.append((request, budget))
        decision = self.decisions[request.segment_id]
        response = ReviewResponse(request.segment_id, decision, request.target if decision != "revise"
                                  else "能量修订为 12 MeV。", [], self.model, 7)
        if decision == "reject":
            raise ReviewRejected("unsafe revision")
        if decision == "revise":
            errors = validator(response.target)
            if errors:
                raise ReviewRejected("review_revision_failed")
        return response


def validator(target):
    return check_scientific(SOURCE, target).errors


def test_review_only_flagged_revise_and_reject(tmp_path):
    flagged = translation(quality_flags=["quantity"], validation_status="failed")
    unaffected = translation(occurrence_id="e" * 64, segment_id=segment_id("Unchanged source"))
    other_segment = segment(occurrence_id="e" * 64, segment_id=segment_id("Unchanged source"),
                            source="Unchanged source")
    reviewer = Reviewer({SEGMENT_ID: "revise"})
    events = []
    outcome = review_flagged([flagged, unaffected], [segment(), other_segment], reviewer, validator,
                             emit=lambda kind, row: events.append((kind, row)))
    assert outcome.status == "passed"
    assert len(reviewer.calls) == 1
    assert outcome.translations[0]["target"] == "能量修订为 12 MeV。"
    assert outcome.translations[0]["validation_status"] == "passed"
    assert outcome.translations[0]["translation_sha256"] == hashlib.sha256(
        "能量修订为 12 MeV。".encode()).hexdigest()
    assert outcome.translations[1]["validation_status"] == "passed"
    assert events[0][1]["decision"] == "revise"
    assert events[0][1]["requested_model"] == reviewer.model

    reviewer = Reviewer({SEGMENT_ID: "reject"})
    with pytest.raises(ReviewRejected, match="unsafe"):
        review_flagged([flagged], [segment()], reviewer, validator)


def test_review_revise_must_revalidate():
    class BadReviewer(Reviewer):
        def review_or_block(self, request, budget, validator=None):
            response = ReviewResponse(request.segment_id, "revise", "能量为 9 MeV。", [], self.model, 1)
            errors = validator(response.target)
            if errors:
                raise ReviewRejected("review_revision_failed: " + "; ".join(errors))
            return response

    with pytest.raises(ReviewRejected, match="review_revision_failed"):
        review_flagged([translation(quality_flags=["quantity"])], [segment()], BadReviewer({}), validator)


def test_review_fixed_budgets_and_one_review(tmp_path):
    rows = [translation(segment_id=segment_id(f"source {number}"), occurrence_id=f"{number:064x}",
                        quality_flags=["quantity"]) for number in range(1, 42)]
    segments = [segment(segment_id=row["segment_id"], occurrence_id=row["occurrence_id"],
                        source=f"source {number}") for number, row in enumerate(rows, 1)]
    reviewer = Reviewer({row["segment_id"]: "accept" for row in rows})
    outcome = review_flagged(rows, segments, reviewer, validator)
    assert len(reviewer.calls) == 40
    assert outcome.status == "manual_review"
    assert outcome.translations[-1]["validation_status"] == "manual_review"
    assert len(outcome.budget.reviewed) == 40

    reviewer = Reviewer({SEGMENT_ID: "accept"})
    with pytest.raises(ReviewRejected, match="already_reviewed"):
        review_flagged([translation(quality_flags=["quantity"])], [segment()], reviewer, validator,
                       budget=ReviewBudget(reviewed={SEGMENT_ID}))

    long_segment = segment(source="x" * 12001)
    reviewer = Reviewer({SEGMENT_ID: "accept"})
    outcome = review_flagged([translation(quality_flags=["quantity"])], [long_segment], reviewer, validator)
    assert outcome.status == "manual_review"
    assert reviewer.calls == []
