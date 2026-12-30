import json
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from index_transport.model_fallback import ModelRouter
from paper_auto.providers.index import (
    IndexModelPolicy,
    IndexProvider,
    ModelUnavailable,
    PolicyError,
    ReviewBudget,
    ReviewRejected,
    ReviewRequest,
    _translation_prompt,
    redo_delay_seconds,
    redo_eligible,
)
from paper_auto.providers.stepfun import StepFunReviewer

POLICY = IndexModelPolicy(
    model_family="Index-Translate",
    preferred_size_b=35,
    fallback_sizes_b=[9],
    preview_sizes_b=[9, 2],
    preferred_model_id="Index-Translate-35B-A3B",
)
MODELS = ["Index-Translate-35B-A3B", "Index-Translate-9B", "Index-Translate-2B"]
SEGMENT = SimpleNamespace(id="segment", source="A scientific source sentence.")


class Client:
    def __init__(self, models=MODELS, failure=None, actual=None):
        self.models, self.failure, self.actual = models, failure, actual
        self.calls = []
        self.requests = []
        self.gets = 0

    def get(self, url, **kwargs):
        self.gets += 1
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"data": [{"id": model, "type": "chat"} for model in self.models]},
        )

    def post(self, url, **kwargs):
        payload = kwargs["json"]
        self.calls.append(payload["model"])
        self.requests.append(payload)
        if self.failure == payload["model"]:
            return httpx.Response(
                503, request=httpx.Request("POST", url), json={"error": "unavailable"}
            )
        actual = payload["model"] if self.actual is None else self.actual
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"model": actual, "choices": [{"message": {"content": "科学译文。"}}]},
        )


def provider(tmp_path, **options):
    client = Client(**options)
    return IndexProvider("http://bridge", POLICY, client=client, work_dir=tmp_path), client


def test_batch_translation_overlaps_and_preserves_order_and_provenance(tmp_path):
    class OverlappingClient(Client):
        def __init__(self):
            super().__init__()
            self.barrier = threading.Barrier(4)

        def post(self, url, **kwargs):
            self.barrier.wait(timeout=5)
            content = kwargs["json"]["messages"][0]["content"]
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={"model": "Index-Translate-35B-A3B",
                      "choices": [{"message": {"content": content.split()[-1] + "-zh"}}]},
            )

    client = OverlappingClient()
    index = IndexProvider("http://bridge", POLICY, client=client, work_dir=tmp_path)
    segments = [
        SimpleNamespace(id=f"s{number}", occurrence_id=f"o{number}",
                        source=f"Translate source{number}")
        for number in range(4)
    ]
    with index:
        result = index.translate(segments, SimpleNamespace(model_policy="quality"))
    assert [row.id for row in result] == [segment.id for segment in segments]
    assert [row.target for row in result] == [f"source{number}-zh" for number in range(4)]
    assert [row.provenance["occurrence_id"] for row in result] == [
        segment.occurrence_id for segment in segments
    ]
    events = list((tmp_path / "model-events").glob("*.json"))
    assert len(events) == 1
    event = json.loads(events[0].read_text())
    assert [row["occurrence_id"] for row in event["occurrences"]] == [
        segment.occurrence_id for segment in segments
    ]


def test_single_segment_translation_remains_direct(tmp_path, monkeypatch):
    index, client = provider(tmp_path)

    def unexpected_executor(*args, **kwargs):
        raise AssertionError("single segment must not create an executor")

    monkeypatch.setattr("paper_auto.providers.index.ThreadPoolExecutor", unexpected_executor)
    with index:
        result = index.translate([SEGMENT], SimpleNamespace(model_policy="quality"))
    assert result[0].id == SEGMENT.id
    assert len(client.requests) == 1
    assert len(list((tmp_path / "model-events").glob("*.json"))) == 1


@pytest.mark.parametrize("max_workers", [0, -1, True, 1.5, "4"])
def test_invalid_max_workers_rejected(max_workers):
    with pytest.raises(ValueError, match="max_workers"):
        IndexProvider("http://bridge", POLICY, client=Client(), max_workers=max_workers)


def test_quality_fallback_to_9b_is_degraded(tmp_path):
    index, client = provider(tmp_path, failure="Index-Translate-35B-A3B")
    with index:
        result = index.translate([SEGMENT], SimpleNamespace(model_policy="quality"))
    assert client.calls == ["Index-Translate-35B-A3B", "Index-Translate-9B"]
    provenance = result[0].provenance
    assert provenance["actual_model"] == "Index-Translate-9B"
    assert provenance["quality_flags"] == ["degraded_model"]
    events = list((tmp_path / "model-events").glob("*.json"))
    assert len(events) == 1
    assert "Index-Translate-9B" in events[0].read_text()


def test_quality_never_uses_2b(tmp_path):
    index, client = provider(tmp_path, failure="Index-Translate-35B-A3B")
    index.policy = POLICY.model_copy(update={"fallback_sizes_b": []})
    with index:
        with pytest.raises(ModelUnavailable):
            index.translate([SEGMENT], SimpleNamespace(model_policy="quality"))
    assert "Index-Translate-2B" not in client.calls


def test_primary_waits_without_fallback(tmp_path):
    index, client = provider(tmp_path, models=["Index-Translate-9B"])
    with index:
        with pytest.raises(ModelUnavailable, match="primary_unavailable"):
            index.translate([SEGMENT], SimpleNamespace(model_policy="primary"))
    assert client.calls == []


def test_missing_actual_model_blocks_publication(tmp_path):
    index, _ = provider(tmp_path, actual="")
    with index:
        result = index.translate([SEGMENT])
    provenance = result[0].provenance
    assert provenance["actual_model"] is None
    assert "model_unverified" in provenance["quality_flags"]
    assert not redo_eligible([provenance], POLICY)


def test_preview_can_use_2b(tmp_path):
    index, client = provider(tmp_path, models=["Index-Translate-2B"])
    with index:
        result = index.translate([SEGMENT], SimpleNamespace(model_policy="preview"))
    assert client.calls == ["Index-Translate-2B"]
    assert result[0].provenance["quality_flags"] == ["degraded_model"]


def test_catalog_ambiguity_waits(tmp_path):
    models = [
        "Index-Translate-35B-A3B",
        "Index-Translate-35B-Other",
        "Index-Translate-9B",
        "Index-Translate-2B",
    ]
    index, client = provider(tmp_path, models=models)
    index.policy = POLICY.model_copy(update={"preferred_model_id": None})
    with index:
        with pytest.raises(PolicyError, match="model_catalog_ambiguous"):
            index.translate([SEGMENT])
    assert client.calls == []


def test_translation_request_contains_language_and_domain_instruction(tmp_path):
    index, client = provider(tmp_path)
    context = SimpleNamespace(
        source_language="en",
        target_language="zh-CN",
        domain=SimpleNamespace(prompt="Use the approved academic terminology."),
        model_policy="quality",
    )
    with index:
        index.translate([SEGMENT], context)
    content = client.requests[0]["messages"][0]["content"]
    assert "Use the approved academic terminology." in content
    assert "Source language: en" in content
    assert "Target language: zh-CN" in content
    assert SEGMENT.source in content
    assert content != SEGMENT.source


def test_translation_prompt_carries_corrected_counts_and_source_anchor_order(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "vendor" / "paperlocale" / "0.8.19" / "src"))
    segment = SimpleNamespace(
        id="markers",
        source="FIGURE 1. ML and ML models use smart meters with {v0}, {v1}, {v2}.",
    )
    context = SimpleNamespace(
        source_language="en",
        target_language="zh-CN",
        domain=None,
        reference_segment_ids=frozenset(),
        repair_feedback={},
        anchor_text={"{v0}": "a", "{v1}": "b", "{v2}": "c"},
    )
    initial = _translation_prompt(segment, context)
    marker_line = initial.split("Required protected source markers and counts: ", 1)[
        1
    ].splitlines()[0]
    markers = json.loads(marker_line)
    assert markers["abbreviation"] == {"ML": 2}
    assert "FIGURE" not in markers["abbreviation"]
    assert markers.get("unit", {}) == {}
    assert markers["formula"] == {"{v0}": 1, "{v1}": 1, "{v2}": 1}
    assert "10,000/1万" in initial
    assert "1940s/20世纪40年代" in initial
    order_line = initial.split("Required source anchor sequence: ", 1)[1].splitlines()[0]
    assert json.loads(order_line) == ["{v0}", "{v1}", "{v2}"]

    repair_context = SimpleNamespace(
        **{
            **vars(context),
            "repair_feedback": {
                segment.id: (
                    "旧译文 {v0}, {v2}, {v1}，ML 模型。",
                    ("abbreviation 标记缺失", "anchor order"),
                ),
            },
        }
    )
    repaired = _translation_prompt(segment, repair_context)
    assert marker_line in repaired
    assert order_line in repaired
    assert "The source segment is authoritative." in repaired
    assert "do not preserve errors in the previous target" in repaired
    assert "Previous target:\n旧译文" in repaired


def test_translation_prompt_accepts_lightweight_domain(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "vendor" / "paperlocale" / "0.8.19" / "src"))
    segment = SimpleNamespace(id="light", source="ML and ML methods.")
    prompt = _translation_prompt(
        segment,
        SimpleNamespace(
            domain=SimpleNamespace(prompt="Use approved terminology."),
            source_language="en",
            target_language="zh-CN",
        ),
    )
    assert '"ML": 2' in prompt


def test_chinese_prose_preserves_abbreviations_without_heading_exemption(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "vendor" / "paperlocale" / "0.8.19" / "src"))
    from paperlocale.contracts import protected_counts, validate_translation

    source = "Human-Centered AI (HCAI) is a relatively new approach."
    target = "以人为中心的AI（HCAI）是一种相对较新的方法。"
    assert protected_counts(source)["abbreviation"] == {"AI": 1, "HCAI": 1}
    assert protected_counts(target)["abbreviation"] == {"AI": 1, "HCAI": 1}
    assert validate_translation(source, target, None) == []
    assert validate_translation(source, "以人为中心的人工智能是一种相对较新的方法。", None)
    assert protected_counts("DATA TYPES, CONTRIBUTIONS, AND SCOPE")["abbreviation"] == {}


def test_chinese_numeric_equivalents_preserve_values_and_reject_changes(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "vendor" / "paperlocale" / "0.8.19" / "src"))
    from paperlocale.contracts import validate_translation

    decades = "The foundations were laid in the 1940s and 1950s."
    assert validate_translation(decades, "基础奠定于20世纪40年代和50年代。", None) == []
    assert any(
        "1940" in error
        for error in validate_translation(decades, "基础奠定于20世纪30年代和50年代。", None)
    )
    quantity = "The initial shift began approximately 10,000 years ago."
    assert validate_translation(quantity, "最初的转变始于约1万年前。", None) == []
    assert validate_translation(quantity, "最初的转变始于约2万年前。", None)


def test_reference_segment_request_is_unchanged_source(tmp_path):
    index, client = provider(tmp_path)
    context = SimpleNamespace(reference_segment_ids=frozenset({SEGMENT.id}), model_policy="quality")
    with index:
        index.translate([SEGMENT], context)
    assert client.requests[0]["messages"][0]["content"] == SEGMENT.source


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def test_immediate_catalog_ready_before_context_manager(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(
        "paper_auto.providers.index.time",
        SimpleNamespace(
            monotonic=clock,
            sleep=clock.sleep,
        ),
    )
    client = Client()
    index = IndexProvider("http://bridge", POLICY, client=client, work_dir=tmp_path)
    try:
        assert index.catalog_snapshot()["loaded"] is True
        assert index.catalog_snapshot()["models"] == MODELS
        assert client.gets == 1
        with index:
            result = index.translate([SEGMENT])
        assert result[0].target == "科学译文。"
        assert client.calls == [POLICY.preferred_model_id]
        assert client.gets == 1
    finally:
        index.close()


def test_delayed_real_catalog_becomes_usable(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(
        "paper_auto.providers.index.time",
        SimpleNamespace(
            monotonic=clock,
            sleep=clock.sleep,
        ),
    )

    class DelayedClient(Client):
        def __init__(self):
            super().__init__()
            self.gets = 0

        def get(self, url, **kwargs):
            self.gets += 1
            if self.gets == 1:
                return httpx.Response(503, request=httpx.Request("GET", url))
            return super().get(url, **kwargs)

    client = DelayedClient()
    policy = POLICY.model_copy(update={"startup_timeout_seconds": 2})
    index = IndexProvider("http://bridge", policy, client=client, work_dir=tmp_path)
    try:
        assert index.catalog_snapshot()["loaded"] is True
        assert client.gets >= 2
        assert index.translate([SEGMENT])[0].provenance["actual_model"] == POLICY.preferred_model_id
        assert client.calls == [POLICY.preferred_model_id]
    finally:
        index.close()


def test_catalog_startup_timeout_is_explicit(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(
        "paper_auto.providers.index.time",
        SimpleNamespace(
            monotonic=clock,
            sleep=clock.sleep,
        ),
    )
    stops = []
    original_stop = ModelRouter.stop

    def stop(router):
        stops.append(router)
        original_stop(router)

    monkeypatch.setattr("paper_auto.providers.index.ModelRouter.stop", stop)

    class UnavailableClient(Client):
        def __init__(self):
            super().__init__()
            self.gets = 0

        def get(self, url, **kwargs):
            self.gets += 1
            return httpx.Response(503, request=httpx.Request("GET", url))

    client = UnavailableClient()
    policy = POLICY.model_copy(update={"startup_timeout_seconds": 2})
    with pytest.raises(ModelUnavailable, match="catalog_startup_timeout"):
        IndexProvider("http://bridge", policy, client=client, work_dir=tmp_path)
    assert 2 <= client.gets <= 3
    assert client.calls == []
    assert len(stops) == 1


def test_directed_repair_feedback_reaches_provider(tmp_path):
    class RepairClient(Client):
        def __init__(self):
            super().__init__()
            self.gets = 0

        def get(self, url, **kwargs):
            self.gets += 1
            return super().get(url, **kwargs)

    client = RepairClient()
    index = IndexProvider("http://bridge", POLICY, client=client, work_dir=tmp_path)
    try:
        context = SimpleNamespace(
            model_policy="quality",
            reference_policy="preserve",
            reference_segment_ids=frozenset(),
            repair_feedback={
                SEGMENT.id: ("<b1>旧的 12 MeV 译文</b1>", ("quantity_mismatch",)),
            },
            anchor_text={"{v0}": "(fixed anchor)"},
        )
        result = index.translate([SEGMENT], context)
        prompt = client.requests[0]["messages"][0]["content"]
        assert "Previous target:\n<b1>旧的 12 MeV 译文</b1>" in prompt
        assert "quantity_mismatch" in prompt
        assert "fixed anchor" in prompt
        assert "anchor order" in prompt and "exact anchor text" in prompt
        assert SEGMENT.source in prompt
        assert result[0].provenance["actual_model"] == POLICY.preferred_model_id
    finally:
        index.close()


def test_redo_eligibility_and_delay():
    good = {
        "actual_model": "Index-Translate-35B-A3B",
        "validation_status": "passed",
        "quality_flags": [],
    }
    assert redo_eligible([good], POLICY)
    assert not redo_eligible([{**good, "actual_model": None}], POLICY)
    assert not redo_eligible([{**good, "actual_model": "Index-Translate-9B"}], POLICY)
    assert [redo_delay_seconds(value) for value in [0, 1, 2, 4, 5, 10]] == [
        60,
        60,
        120,
        480,
        900,
        900,
    ]


def test_native_long_requires_advertisement_and_probe(tmp_path):
    policy = POLICY.model_copy(update={"long_context_candidates": ["IndexTeam/Index-Nailong-9B"]})
    index = IndexProvider(
        "http://bridge", policy, client=Client(models=["IndexTeam/Index-Nailong-9B"])
    )
    with index:
        assert not index.enable_native_long(False)
        assert index.enable_native_long(True)


class ReviewClient:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(kwargs["json"])
        result = self.result
        if isinstance(result, list):
            result = result.pop(0)
        content = result if isinstance(result, str) else json.dumps(result)
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"model": "step-5", "choices": [{"message": {"content": content}}]},
        )


def request(segment_id="s1", source="source", target="target"):
    return ReviewRequest(segment_id, source, target, ["quantity"])


def test_stepfun_revise_revalidates():
    client = ReviewClient(
        {"segment_id": "s1", "decision": "revise", "target": "fixed", "issues": []}
    )
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    response = reviewer.review_or_block(
        request(), ReviewBudget(), lambda target: [] if target == "fixed" else ["bad"]
    )
    assert response.decision == "revise"
    assert response.actual_model == "step-5"




def test_stepfun_removes_only_redundant_marker_adjacent_closer_with_provenance():
    source = "The estimate is {v0}."
    target = "估计值为{v0}）。"
    anchors = {"{v0}": "3)"}
    client = ReviewClient({
        "segment_id": "s1", "decision": "revise", "target": target, "issues": []})
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)

    def validate(candidate):
        def expanded(text):
            for marker, anchor in anchors.items():
                text = text.replace(marker, anchor)
            return text

        def brackets(text):
            return "".join(c for c in text.translate(str.maketrans("（）［］", "()[]"))
                           if c in "()[]")

        if brackets(expanded(source)) == brackets(expanded(candidate)):
            return []
        return ["restored_content 还原固定锚点后括号不配对：原文括号序列 '()'；译文括号序列 ')）'"]

    response = reviewer.review_or_block(
        request(source=source, target=target), ReviewBudget(), validate)
    assert response.target == "估计值为{v0}。"
    evidence = response.normalization
    assert evidence["kind"] == "reviewed_anchor_bracket_normalization"
    assert evidence["operation"] == "remove_adjacent_closer"
    assert evidence["marker"] == "{v0}"
    assert evidence["edits"] == [
        {"offset": 8, "original": "）", "replacement": None,
"end_offset": 9}]
    assert evidence["source_bracket_profile"] == evidence["target_bracket_profile"] == ""
    assert len(evidence["source_sha256"]) == len(evidence["original_target_sha256"]) == 64
    assert len(client.calls) == 1


def test_stepfun_moves_one_closer_across_one_marker():
    source = "x（{v0}）y"
    target = "x（{v0}）y"
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    error = "restored_content 还原固定锚点后括号不配对：原文括号序列 '()'；译文括号序列 '（）'"
    candidate, evidence = reviewer._normalize_anchor_brackets(
        target, [error], lambda value: [] if value == "x（）{v0}y" else [error], source)
    assert candidate == "x（）{v0}y"
    assert evidence["operation"] == "move_closer_across_marker"
    assert evidence["edits"] == [
        {"offset": 6, "original": "）", "replacement": None, "end_offset": 7},
        {"offset": 2, "original": "", "replacement": "）", "end_offset": 2}]

def test_stepfun_never_deletes_non_anchor_bracket_even_if_validator_passes():
    source = "The correlation {v0}, Pearson) supports the result."
    target = "相关性{v0}中的结果（皮尔逊相关系数）支持该结论。"
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    error = "restored_content 还原固定锚点后括号不配对：duplicate"
    candidate, evidence = reviewer._normalize_anchor_brackets(
        target, [error], lambda _candidate: [], source)
    assert candidate is None and evidence is None


def test_stepfun_anchor_recovery_rejects_ambiguous_and_source_profile_mismatch():
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    error = "restored_content 还原固定锚点后括号不配对：duplicate"
    for target in ("x){v0})", "x){v0}("):
        candidate, evidence = reviewer._normalize_anchor_brackets(
            target, [error], lambda _candidate: [], "x{v0}y")
        assert candidate is None and evidence is None


def test_stepfun_restores_unique_missing_abbreviation_with_provenance():
    from paperlocale.contracts import validate_translation

    source = "Artificial intelligence (AI) methods."
    target = "人工智能方法。"
    client = ReviewClient({
        "segment_id": "s1", "decision": "accept", "target": target, "issues": []})
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    response = reviewer.review_or_block(
        request(source=source, target=target), ReviewBudget(),
        lambda candidate: validate_translation(source, candidate, None))
    assert response.decision == "accept"
    assert response.target == "人工智能（AI）方法。"
    assert response.normalization["kind"] == "reviewed_abbreviation_restoration"
    assert response.normalization["edits"] == [
        {"offset": 4, "original": "", "replacement": "（AI）",
"end_offset": 4}]
    assert len(response.normalization["source_sha256"]) == 64
    assert len(response.normalization["target_sha256"]) == 64


@pytest.mark.parametrize("source,target", [
    ("AI and AI methods.", "人工智能方法。"),
    ("Artificial intelligence (AI) methods.", "人工智能方法与人工智能应用。"),
])
def test_stepfun_abbreviation_recovery_rejects_ambiguous_or_duplicate(source, target):
    from paperlocale.contracts import validate_translation

    client = ReviewClient({
        "segment_id": "s1", "decision": "revise", "target": target, "issues": []})
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    with pytest.raises(PolicyError, match="review_revision_failed"):
        reviewer.review_or_block(request(source=source), ReviewBudget(),
                                 lambda candidate: validate_translation(source, candidate, None))
    assert len(client.calls) == 2


@pytest.mark.parametrize("source,target,abbreviation,expected", [
    ("TASK FORMULATION We study guard policies.",
     "任务表述 我们研究守卫策略。", "TASK", "任务表述（TASK） 我们研究守卫策略。"),
    ("ETHICS STATEMENT This work is defensive research.",
     "伦理声明 本研究用于防御性研究。", "ETHICS", "伦理声明（ETHICS） 本研究用于防御性研究。"),
])
def test_stepfun_restores_unique_heading_abbreviation(source, target, abbreviation, expected):
    from paperlocale.contracts import validate_translation

    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    errors = [f"abbreviation 标记缺失：{{{abbreviation!r}: 1}}；原文要求 {{{abbreviation!r}: 1}}；译文实际 {{{abbreviation!r}: 0}}"]
    candidate, evidence = reviewer._restore_missing_abbreviation(
        source, target, errors, lambda value: validate_translation(source, value, None))
    assert candidate == expected
    assert evidence["abbreviation"] == abbreviation
    assert evidence["edits"][0]["replacement"] == f"（{abbreviation}）"


def test_stepfun_heading_abbreviation_rejects_missing_or_ambiguous_heading():
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    errors = ["abbreviation 标记缺失：{'ETHICS': 1}；原文要求 {'ETHICS': 1}；译文实际 {'ETHICS': 0}"]
    for source, target in [
        ("The ETHICS STATEMENT is clear.", "伦理声明 本研究用于防御性研究。"),
        ("ETHICS STATEMENT This work is defensive.", "本研究用于防御性研究。"),
        ("ETHICS STATEMENT ETHICS STATEMENT", "伦理声明 本研究用于防御性研究。"),
    ]:
        candidate, evidence = reviewer._restore_missing_abbreviation(
            source, target, errors, lambda _value: [])
        assert candidate is None and evidence is None


def test_stepfun_abbreviation_recovery_rejects_split_heading():
    source = "TASK FORMULATION We evaluate the system."
    target = "任务 表述 我们评估系统。"
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    errors = ["abbreviation 标记缺失：{'TASK': 1}；原文要求 {'TASK': 1}；译文实际 {'TASK': 0}"]
    candidate, evidence = reviewer._restore_missing_abbreviation(
        source, target, errors, lambda _candidate: [])
    assert candidate is None and evidence is None


def test_stepfun_abbreviation_recovery_accepts_complete_heading_token():
    source = "TASK FORMULATION We evaluate the system."
    target = "任务表述 我们评估系统。"
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    errors = ["abbreviation 标记缺失：{'TASK': 1}；原文要求 {'TASK': 1}；译文实际 {'TASK': 0}"]
    candidate, evidence = reviewer._restore_missing_abbreviation(
        source, target, errors, lambda _candidate: [])
    assert candidate == "任务表述（TASK） 我们评估系统。"
    assert evidence["referent"] == "任务表述"


def test_stepfun_recovery_requires_complete_validator():
    source = "Artificial intelligence (AI) methods."
    target = "人工智能方法。"
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    errors = ["abbreviation 标记缺失：{'AI': 1}；原文要求 {'AI': 1}；译文实际 {'AI': 0}"]
    candidate, evidence = reviewer._restore_missing_abbreviation(
        source, target, errors, lambda _candidate: ["quantity mismatch"])
    assert candidate is None and evidence is None


def test_stepfun_retries_once_with_failed_target_and_exact_errors():
    source = "Energy is 12 MeV."
    target = "能量为 12 MeV。"
    client = ReviewClient([
        {"segment_id": "s1", "decision": "revise", "target": target, "issues": []},
        {"segment_id": "s1", "decision": "revise", "target": "能量为 12 MeV。", "issues": []},
    ])
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    budget = ReviewBudget(maximum_segments=1)
    response = reviewer.review_or_block(
        request(source=source, target=target), budget,
        lambda candidate: [] if candidate == "能量为 12 MeV。" and len(client.calls) == 2 else ["quantity"])
    assert response.target == "能量为 12 MeV。"
    assert len(client.calls) == 2
    retry = json.loads(client.calls[1]["messages"][1]["content"])
    assert retry["target"] == target
    assert retry["errors"] == ["quantity"]
    assert budget.reviewed == {"s1"}
    assert budget.characters == len(source)


def test_stepfun_shared_budget_allows_retry_per_admitted_request():
    source = "Energy is 12 MeV."
    target = "能量为 12 MeV。"
    client = ReviewClient([
        {"segment_id": "s1", "decision": "revise", "target": target, "issues": []},
        {"segment_id": "s1", "decision": "revise", "target": target, "issues": []},
        {"segment_id": "s2", "decision": "revise", "target": target, "issues": []},
        {"segment_id": "s2", "decision": "revise", "target": target, "issues": []},
    ])
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    budget = ReviewBudget(maximum_segments=3, reviewed={"previous"}, characters=7)

    def validate(candidate):
        return [] if len(client.calls) in {2, 4} else ["quantity"]

    for segment_id in ("s1", "s2"):
        response = reviewer.review_or_block(
            request(segment_id, source, target), budget, validate)
        assert response.segment_id == segment_id
    assert len(client.calls) == 4
    assert budget.reviewed == {"previous", "s1", "s2"}
    assert budget.characters == 7 + 2 * len(source)


def test_stepfun_retry_final_invalid_target_fails_closed():
    client = ReviewClient([
        {"segment_id": "s1", "decision": "revise", "target": "bad", "issues": []},
        {"segment_id": "s1", "decision": "revise", "target": "still bad", "issues": []},
    ])
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    with pytest.raises(PolicyError, match="review_revision_failed") as failure:
        reviewer.review_or_block(request(), ReviewBudget(), lambda _target: ["quantity"])
    assert failure.value.review_target == "still bad"
    assert failure.value.review_errors == ["quantity"]
    assert len(client.calls) == 2


def test_stepfun_retry_reject_is_not_retried_again():
    client = ReviewClient([
        {"segment_id": "s1", "decision": "revise", "target": "bad", "issues": []},
        {"segment_id": "s1", "decision": "reject", "target": "bad", "issues": ["unsafe"]},
    ])
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    with pytest.raises(ReviewRejected, match="unsafe"):
        reviewer.review_or_block(request(), ReviewBudget(), lambda _target: ["quantity"])
    assert len(client.calls) == 2


def test_stepfun_does_not_retry_identity_mismatch_or_invalid_response():
    for result in [
        {"segment_id": "other", "decision": "revise", "target": "bad", "issues": []},
        {"segment_id": "s1", "decision": "accept", "target": "changed", "issues": []},
        {"segment_id": "s1", "decision": "unknown", "target": "bad", "issues": []},
    ]:
        client = ReviewClient(result)
        reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
        with pytest.raises(PolicyError, match="stepfun_response_invalid"):
            reviewer.review_or_block(request(), ReviewBudget(), lambda _target: ["quantity"])
        assert len(client.calls) == 1


@pytest.mark.parametrize("brackets,expected_calls", [(12, 2), (14, 0)])
def test_stepfun_normalization_bounds_local_search(brackets, expected_calls):
    source = "x（y）" + "（" * (brackets // 2) + "）" * (brackets // 2) + "{v0}"
    target = "x（y）" + "（" * (brackets // 2) + "）" * (brackets // 2) + "{v0}）"
    error = "restored_content 还原固定锚点后括号不配对：duplicate"
    calls = []

    def validate(_candidate):
        calls.append(None)
        return [error]

    normalized, evidence = StepFunReviewer._normalize_anchor_brackets(
        target, [error], validate, source)
    assert normalized is None and evidence is None
    assert len(calls) == expected_calls


def test_stepfun_recovers_duplicate_closer_from_expanded_anchor_source_profile():
    source = "A (expect {v0} is unknown (secrets))), and {v1} precedes {v2}."
    anchors = {"{v0}": "P(x))", "{v1}": "d", "{v2}": "(train"}
    target = "A（期望{v0}未知（秘密）），且{v1}在{v2}）之前"
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    error = "restored_content 还原固定锚点后括号不配对：原文括号序列 '(()())()()()(()'；译文括号序列 '（()())）()()（）(()'"
    candidate, evidence = reviewer._normalize_anchor_brackets(
        target, [error], lambda _candidate: [], source, anchors)
    assert candidate == "A（期望{v0}未知（秘密）），且{v1}在）{v2}之前"
    assert evidence["operation"] == "move_closer_across_marker"
    assert evidence["expanded_source_bracket_profile"] == "(())()))("
    assert evidence["expanded_target_bracket_profile"] == evidence["expanded_source_bracket_profile"]
    assert evidence["edits"] == [
        {"offset": 26, "original": "）", "replacement": None,
"end_offset": 27},
        {"offset": 22, "original": "", "replacement": "）",
"end_offset": 22}]


def test_stepfun_recovers_duplicate_closer_from_anchor_ending_in_closer():
    source = "A (expect {v0} is unknown (secrets)), and {v1} precedes {v2}."
    anchors = {"{v0}": "P(x))", "{v1}": "d", "{v2}": "(train)"}
    target = "A（期望{v0}未知（秘密）），且{v1}在{v2}）之前"
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    error = "restored_content 还原固定锚点后括号不配对：原文括号序列 '(()())()()()(()'；译文括号序列 '（()())）()()（）(()'"
    candidate, evidence = reviewer._normalize_anchor_brackets(
        target, [error], lambda _candidate: [], source, anchors)
    assert candidate == "A（期望{v0}未知（秘密）），且{v1}在{v2}之前"
    assert evidence["operation"] == "remove_adjacent_closer"
    assert evidence["expanded_source_bracket_profile"] == evidence["expanded_target_bracket_profile"]
    assert evidence["edits"] == [
        {"offset": 26, "original": "）", "replacement": None,
"end_offset": 27}]


def test_stepfun_recovers_closer_supplied_by_source_anchor_after_local_span():
    source = "A (expect {v0} is unknown (secrets), and {v1} precedes {v2}."
    anchors = {"{v0}": "P(x))", "{v1}": "P(xuser))", "{v2}": "d"}
    target = "A（期望{v0}未知（秘密），且{v1}的期望）在{v2}之前"
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    error = "restored_content 还原固定锚点后括号不配对：原文括号序列 '(()())()()()(()'；译文括号序列 '（()())）()()（）(()'"
    candidate, evidence = reviewer._normalize_anchor_brackets(
        target, [error], lambda value: [] if value == target.replace("的期望）", "的期望") else [error],
        source, anchors)
    assert candidate == "A（期望{v0}未知（秘密），且{v1}的期望在{v2}之前"
    assert evidence["operation"] == "remove_anchor_supplied_closer"
    assert evidence["marker"] == "{v1}"
    assert evidence["source_opening_offset"] == source.index("(expect")
    assert evidence["target_closer_offset"] == target.index("的期望）") + 3
    assert evidence["expanded_source_bracket_profile"] == evidence["expanded_target_bracket_profile"]


def test_stepfun_rejects_local_closer_without_source_anchor_evidence():
    source = "A (expect {v0} is unknown (secrets), and {v1} precedes {v2}."
    anchors = {"{v0}": "P(x))", "{v1}": "P(xuser", "{v2}": "d"}
    target = "A（期望{v0}未知（秘密），且{v1}的期望）在{v2}之前"
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=ReviewClient({}))
    error = "restored_content 还原固定锚点后括号不配对：原文括号序列 '(()())()()()(()'；译文括号序列 '（()())）()()（）(()'"
    candidate, evidence = reviewer._normalize_anchor_brackets(
        target, [error], lambda _value: [], source, anchors)
    assert candidate is None and evidence is None


def test_stepfun_review_requires_exact_marker_preservation():
    client = ReviewClient({
        "segment_id": "s1", "decision": "accept", "target": "target", "issues": [],
    })
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    reviewer.review(
        ReviewRequest("s1", "source", "target", ["bad"], {"{v0}": "(x)"}),
        ReviewBudget(),
    )
    prompt = client.calls[0]["messages"][0]["content"]
    user_payload = json.loads(client.calls[0]["messages"][1]["content"])
    assert "exactly once" in prompt
    assert "ellips" in prompt.lower()
    assert user_payload["anchors"] == {"{v0}": "(x)"}
    assert "Never delete, renumber, translate, or duplicate a marker" in prompt


def test_stepfun_accept_still_requires_complete_validation():
    client = ReviewClient({
        "segment_id": "s1", "decision": "accept", "target": "target", "issues": [],
    })
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    with pytest.raises(PolicyError, match="review_accept_failed") as failure:
        reviewer.review_or_block(request(), ReviewBudget(), lambda _target: ["quantity"])
    assert failure.value.review_target == "target"


def test_stepfun_accept_cannot_change_the_reviewed_target():
    client = ReviewClient({
        "segment_id": "s1", "decision": "accept", "target": "changed", "issues": [],
    })
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    with pytest.raises(PolicyError, match="stepfun_response_invalid"):
        reviewer.review_or_block(request(), ReviewBudget(), lambda _target: [])


def test_stepfun_reject_blocks():
    client = ReviewClient(
        {"segment_id": "s1", "decision": "reject", "target": "target", "issues": ["unsafe"]}
    )
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    with pytest.raises(ReviewRejected, match="unsafe"):
        reviewer.review_or_block(request(), ReviewBudget())


def test_stepfun_budget_and_one_review():
    client = ReviewClient(
        {"segment_id": "s1", "decision": "accept", "target": "target", "issues": []}
    )
    reviewer = StepFunReviewer("http://stepfun", "fixture", client=client)
    budget = ReviewBudget()
    reviewer.review(request(), budget)
    with pytest.raises(PolicyError, match="segment_already_reviewed"):
        reviewer.review(request(), budget)
    budget = ReviewBudget(maximum_segments=1)
    reviewer.review(request(), budget)
    with pytest.raises(PolicyError, match="review_budget_exceeded"):
        reviewer.review(request("s2"), budget)
    with pytest.raises(PolicyError, match="review_budget_exceeded"):
        reviewer.review(request("long"), ReviewBudget(maximum_characters=2))
