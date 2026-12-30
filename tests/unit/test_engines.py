import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pymupdf as fitz
import pytest

from paper_auto.engines.babeldoc import (
    BabelDocEngineError,
    detect_no_fit,
    is_fallback_error,
    load_stage_captures,
    make_translator,
    map_stage_capture,
    reference_region,
    verify_reference_pdf,
)
from paper_auto.engines.base import EngineContext
from paper_auto.engines.paperlocale import (
    FALLBACK_ERRORS,
    PaperLocaleAdapter,
    PaperLocaleEngineError,
    _archive_upstream_inputs,
    _rebind_resume_manifest,
    _restore_upstream_inputs,
)
from paper_auto.ir import sha256_file


class Checkpoint:
    def __init__(self):
        self.stages = []

    def write(self, stage, payload, **fields):
        assert fields["input_sha256"] and fields["artifact_sha256"]
        self.stages.append((stage, payload, fields))


class Provider:
    def translate(self, segments, context):
        return [SimpleNamespace(id=segment.id, target=segment.source.replace("soil moisture", "土壤湿度"),
                                provenance={"requested_model": "35B", "actual_model": "35B",
                                            "route_reason": "smoke", "quality_flags": []})
                for segment in segments]


def _box(x=10, y=700, x2=100, y2=720):
    return {"x": x, "y": y, "x2": x2, "y2": y2}


def _row(pid, text, *, page=1, label="plain text", outcome="Translated", target=None, scale=1):
    content = [{"StyledSourceText": {"value": {"characters": [
        {"bounding_box": {"x": 10 + index, "y": 710, "x2": 11 + index, "y2": 720},
         "payload": {"SourceGlyph": {"decode": {"Decoded": {"text": char}}}}}
        for index, char in enumerate(text)]}}}]
    translated = [{"TranslatedText": {"value": {"unicode": target if target is not None else text}}}]
    return {"id": pid, "page": page, "bounding_box": _box(),
            "origin": {"DocumentText": {"layout_id": pid, "raw_layout_label": label,
                                        "layout_role": "LlmBody"}},
            "source_content": content, "content": translated,
            "translation_outcome": ({outcome: {"reason": "ReturnedUnchanged", "formulas": []}}
                                    if outcome == "Passthrough" else
                                    {outcome: {"path": "Ordinary", "formulas": []}}),
            "typesetting_outcome": "PassthroughPreserved" if outcome == "Passthrough" else
                                    {"Fitted": {"scale": scale, "expanded_box": False}},
            "_capture_layouts": [{"id": pid, "class_name": label}]}


def _stages(rows, translations=None, typesetting=None):
    return {"paragraph": rows,
            "translation": translations if translations is not None else rows,
            "typesetting": typesetting if typesetting is not None else rows}


def _event(text, target, model="35B"):
    return {"source": text, "target": target, "status": "translated", "requested_model": model,
            "actual_model": model, "route_reason": "primary", "created_at": "now"}


def _reference_pdf(path, *, duplicate=False, heading="References"):
    with fitz.open() as pdf:
        page = pdf.new_page(width=595, height=842)
        page.insert_text((72, 60), heading, fontsize=16)
        page.insert_text((72, 95), "[1] Doe, J. Scientific result. DOI: 10.1234/example. https://example.org/a", fontsize=10)
        page.insert_text((72, 125), "[2] Roe, J. Second result. DOI: 10.1234/second.", fontsize=10)
        if duplicate:
            page.insert_text((72, 155), "[2] Roe, J. Second result. DOI: 10.1234/second.", fontsize=10)
        pdf.save(path)


def test_fallback_whitelist_excludes_content_and_no_fit():
    assert set(FALLBACK_ERRORS) == {
        "unsupported_page_subset",
        "unsupported_rotated_page",
        "paperlocale_preflight_failed",
        "paperlocale_preservation_failed",
        "paperlocale_layout_failed",
        "paperlocale_source_glyph_failed",
    }
    for error in FALLBACK_ERRORS:
        assert is_fallback_error(PaperLocaleEngineError(error, error))
    for error in ("qa_blocked", "no_fit", "scientific_validation_failed", "source_identity_changed",
                  "prefix_unsupported_page_subset_suffix"):
        assert not is_fallback_error(error)
    assert not is_fallback_error(BabelDocEngineError("reference_preservation_failed", "changed"))


def test_paperlocale_subpixel_tolerance_and_paragraph_anchor_reorder():
    from paperlocale.safe_text import clear_subpixel_noise, regions_visually_equal
    from paperlocale.source_layout import anchor_errors
    from PIL import Image

    # Sub-pixel float32 rounding (delta=1..4) is absorbed; real visible diffs still fail.
    before = Image.new("RGB", (20, 20), (248, 248, 245))
    tiny_drift = Image.new("RGB", (20, 20), (248, 248, 245))
    tiny_drift.putpixel((5, 5), (247, 247, 245))
    tiny_drift.putpixel((6, 6), (251, 250, 247))
    assert regions_visually_equal(before, tiny_drift, [0, 0, 10, 10]) is True
    assert regions_visually_equal(before, tiny_drift, [0, 0, 10, 10], tolerance=0) is False

    real_change = Image.new("RGB", (20, 20), (248, 248, 245))
    real_change.putpixel((5, 5), (10, 10, 10))
    assert regions_visually_equal(before, real_change, [0, 0, 10, 10]) is False
    assert clear_subpixel_noise(Image.new("RGB", (4, 4), (4, 3, 2))).getbbox() is None
    assert clear_subpixel_noise(Image.new("RGB", (4, 4), (5, 0, 0))).getbbox() is not None

    # Paragraph mode allows natural Chinese word-order reordering of {vN} anchors
    # while still strictly rejecting dropped or duplicated markers.
    unit = {
        "source": "We plot {v0}, {v1} in Figure {v2}.",
        "anchors": [{"text": "A"}, {"text": "B"}, {"text": "3"}],
    }
    reordered = "我们在图{v2}中绘制了{v0}和{v1}。"
    assert anchor_errors(unit, reordered, allow_reorder=False)
    assert anchor_errors(unit, reordered, allow_reorder=True) == []
    assert anchor_errors(unit, "我们在图{v2}中绘制了{v0}。", allow_reorder=True)
    assert anchor_errors(unit, "我们在图{v2}中绘制了{v0}、{v0}和{v1}。", allow_reorder=True)


@pytest.mark.parametrize("outcome", [
    "ExhaustedNoFit", "PartialRenderFailed", "MissingStyleSkipped", "MissingBoxFallback",
    {"Unknown": {}}, {}, None,
    {"ExhaustedNoFit": {"fallback_scale": 0.5}},
    {"MissingBoxFallback": {"scale": 0.5}},
    {"PartialRenderFailed": {"scale": 0.5}},
    "PassthroughPreserved",
])
def test_every_unproven_typesetting_outcome_blocks(outcome):
    row = _row(1, "Body")
    row["typesetting_outcome"] = outcome
    if outcome == "PassthroughPreserved":
        row["translation_outcome"] = {"Translated": {"path": "Ordinary", "formulas": []}}
    assert detect_no_fit({"typesetting": [row]})


@pytest.mark.parametrize("outcome", ["Fitted", "PassthroughPreserved"])
def test_proven_typesetting_outcomes_pass(outcome):
    assert detect_no_fit({"typesetting": [_row(1, "Body", outcome="Translated" if outcome == "Fitted" else "Passthrough")]}) == []


def test_stage_mapping_uses_source_glyph_occurrences_and_coordinates():
    first = _row(1, "Same", target="相同")
    second = _row(2, "Same", page=2, target="相同")
    doc = map_stage_capture(_stages([first, second]), [(200, 800), (200, 800)], "a" * 64,
                            [_event("Same", "相同")])
    assert len(doc.segments) == 2
    assert len({row["occurrence_id"] for row in doc.segments}) == 2
    assert all(row["identity_source"] == "glyphs" for row in doc.segments)
    assert doc.segments[0]["locations"][0]["bbox"] == [10, 80, 100, 100]


def test_stage_mapping_classifies_caption_table_cell_formula_and_header():
    rows = [
        _row(1, "Caption", label="figure_caption", target="图注"),
        _row(2, "Cell", page=1, label="table_cell", target="单元格"),
        _row(3, "x", page=1, target="公式"),
        _row(4, "Header", page=1, target="页眉"),
    ]
    rows[2]["source_content"] = [{"Formula": 0}]
    rows[2]["content"] = [{"Formula": 0}]
    rows[2]["_formulas"] = [{"layout_box": _box(), "protection_reason": "LayoutBox"}]
    rows[3]["bounding_box"] = _box(y=5, y2=15)
    doc = map_stage_capture(_stages(rows), [(200, 800), (200, 800)], "a" * 64,
                            [_event("Caption", "图注"), _event("Cell", "单元格"),
                             _event("x", "公式"), _event("Header", "页眉")])
    assert [row["kind"] for row in doc.segments] == ["caption", "table_cell", "formula", "header_footer"]
    assert doc.segments[2]["protected_objects"][0]["evidence"]["protection_reason"] == "LayoutBox"


def test_stage_mapping_rejects_missing_and_conflicting_model_evidence():
    row = _row(1, "Body", target="正文")
    stages = _stages([row])
    with pytest.raises(BabelDocEngineError, match="no provider event"):
        map_stage_capture(stages, [(200, 800)], "a" * 64, [])
    event = _event("Body", "正文")
    with pytest.raises(BabelDocEngineError, match="conflicting models"):
        map_stage_capture(stages, [(200, 800)], "a" * 64, [event, dict(event, actual_model="9B")])
    # A second call that produced different text is not evidence for this
    # delivery, so the call that produced it is attributed without a conflict.
    doc = map_stage_capture(stages, [(200, 800)], "a" * 64, [event, dict(event, target="different")])
    assert doc.translations[0]["target"] == "正文"
    # When no call produced the delivered text the whole set still conflicts.
    with pytest.raises(BabelDocEngineError, match="conflicting models"):
        map_stage_capture(stages, [(200, 800)], "a" * 64,
                          [dict(event, target="different"), dict(event, target="other")])
    doc = map_stage_capture(stages, [(200, 800)], "a" * 64,
                            [dict(event, actual_model=None)])
    assert "model_unverified" in doc.translations[0]["quality_flags"]


def test_duplicate_paragraph_identity_is_rejected(tmp_path):
    import zlib
    row = _row(1, "Body", target="正文")
    payload = json.dumps({"pages": [{"page_number": 0, "paragraphs": [row, row]}]}).encode()
    for name in ("paragraph", "translation", "typesetting"):
        (tmp_path / f"{name}.json.zst").write_bytes(zlib.compress(payload))
    with pytest.raises(BabelDocEngineError, match="duplicate paragraph identities"):
        load_stage_captures(tmp_path)


def test_reference_region_rejects_missing_or_ambiguous_headings(tmp_path):
    missing = tmp_path / "missing.pdf"
    _reference_pdf(missing, heading="Bibliography entries")
    with pytest.raises(BabelDocEngineError) as error:
        reference_region(missing)
    assert error.value.code == "unsupported_reference_layout"
    ambiguous = tmp_path / "ambiguous.pdf"
    _reference_pdf(ambiguous)
    with fitz.open(ambiguous) as pdf:
        pdf[0].insert_text((300, 60), "References", fontsize=16)
        pdf.save(tmp_path / "ambiguous2.pdf")
    with pytest.raises(BabelDocEngineError) as error:
        reference_region(tmp_path / "ambiguous2.pdf")
    assert error.value.code == "unsupported_reference_layout"


def test_independent_reference_pdf_comparison_passes_preserved_sequence(tmp_path):
    source, output = tmp_path / "source.pdf", tmp_path / "output.pdf"
    _reference_pdf(source)
    import shutil
    shutil.copyfile(source, output)
    verify_reference_pdf(source, output, reference_region(source))


def test_independent_reference_comparison_blocks_changed_text_doi_geometry_and_count(tmp_path):
    source, output = tmp_path / "source.pdf", tmp_path / "output.pdf"
    _reference_pdf(source)
    region = reference_region(source)
    with fitz.open(source) as pdf:
        page = pdf[0]
        for rect in page.search_for("Scientific result"):
            page.add_redact_annot(rect, fill=(1, 1, 1))
        page.apply_redactions()
        page.insert_text((72, 95), "[1] Doe, J. Changed result. DOI: 10.9999/changed. https://example.org/a", fontsize=10)
        pdf.save(output)
    with pytest.raises(BabelDocEngineError) as error:
        verify_reference_pdf(source, output, region)
    assert error.value.code == "reference_preservation_failed"

    with fitz.open(source) as pdf:
        pdf[0].insert_text((72, 155), "[2] Roe, J. Second result. DOI: 10.1234/second.", fontsize=10)
        pdf.save(output)
    with pytest.raises(BabelDocEngineError) as error:
        verify_reference_pdf(source, output, region)
    assert error.value.code == "reference_preservation_failed"

    output.unlink()
    shutil.copyfile(source, output)
    with fitz.open(source) as pdf:
        for rect in pdf[0].search_for("Second result"):
            pdf[0].add_redact_annot(rect)
        pdf.save(tmp_path / "redacted.pdf")
    with fitz.open(tmp_path / "redacted.pdf") as pdf:
        pdf[0].insert_text((72, 125), "[2] Roe, J. Second result. DOI: 10.1234/second.", fontsize=10)
        pdf.save(output)
    with pytest.raises(BabelDocEngineError):
        verify_reference_pdf(source, output, region)


def test_reference_mapping_rejects_unmatched_duplicate_and_translated_references(tmp_path):
    source = tmp_path / "source.pdf"
    _reference_pdf(source, duplicate=True)
    region = reference_region(source)
    texts = list(region.texts)
    rows = [_row(index, text, target=text if index > 0 else text, page=1,
                 outcome="Passthrough" if index > 0 else "Translated")
            for index, text in enumerate(texts[:-1])]
    for index, row in enumerate(rows):
        row["bounding_box"] = _box(y=700 - index * 20)
        for component in row["source_content"]:
            for char in component["StyledSourceText"]["value"]["characters"]:
                char["bounding_box"]["x"] += index * 10
    rows[0]["bounding_box"] = _box(x=72, y=782, x2=154, y2=800)
    rows[0]["_capture_layouts"] = [{"id": 0, "class_name": "title"}]
    events = [_event(text, text) for text in texts[1:]]
    with pytest.raises(BabelDocEngineError) as error:
        map_stage_capture(_stages(rows), [(200, 800), (595, 842)], "a" * 64, events, texts)
    assert error.value.code == "reference_preservation_failed"
    rows = [_row(index, text, target="已翻译" if index == 1 else text, page=1,
                 outcome="Translated" if index == 1 else "Passthrough")
            for index, text in enumerate(texts)]
    with pytest.raises(BabelDocEngineError, match="reference .* was translated"):
        map_stage_capture(_stages(rows), [(200, 800), (595, 842)], "a" * 64, events, texts)


def test_babeldoc_translator_uses_batch_translation_and_preserves_evidence(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    class BaseTranslator:
        def __init__(self, lang_in, lang_out, ignore_cache=False):
            assert (lang_in, lang_out, ignore_cache) == ("en", "zh-CN", True)

    module = ModuleType("babeldoc.translator.translator")
    module.BaseTranslator = BaseTranslator
    monkeypatch.setitem(sys.modules, "babeldoc.translator.translator", module)

    class BatchProvider:
        def __init__(self):
            self.calls = []

        def translate(self, segments, context):
            self.calls.append((segments, context))
            segment = segments[0]
            assert segment.source == segment.text == "Body"
            assert segment.id == segment.occurrence_id
            return [SimpleNamespace(target="译文", provenance={
                "requested_model": "35B", "actual_model": "9B",
                "route_reason": "primary_unavailable", "quality_flags": ["degraded_model"],
                "created_at": "now",
            })]

    provider = BatchProvider()
    translator = make_translator(provider, tmp_path, {"Reference paragraph"}, "35B")
    assert translator.do_translate("Body") == "译文"
    assert translator.do_translate("Reference paragraph") == "Reference paragraph"
    assert translator.do_translate("<b1>Reference paragraph") == "<b1>Reference paragraph"
    assert len(provider.calls) == 1
    events = [json.loads(path.read_text()) for path in tmp_path.glob("*.json")]
    translated = next(event for event in events if event["status"] == "translated")
    assert translated == {
        "source": "Body", "target": "译文", "status": "translated",
        "requested_model": "35B", "actual_model": "9B",
        "route_reason": "primary_unavailable", "quality_flags": ["degraded_model"],
        "created_at": "now",
    }
    preserved = [event for event in events if event["status"] == "reference_preserved"]
    assert len(preserved) == 2
    assert {event["target"] for event in preserved} == {"Reference paragraph", "<b1>Reference paragraph"}
    with pytest.raises(NotImplementedError):
        translator.do_llm_translate("Body")


def test_stage_mapping_reads_canonical_provider_batch_occurrences():
    row = _row(1, "Body", target="正文")
    event = {"source": "Body", "target": "正文", "requested_model": "35B",
             "actual_model": "35B", "route_reason": "preferred_available",
             "quality_flags": [], "status": "succeeded", "created_at": "now"}
    document = map_stage_capture(_stages([row]), [(200, 800)], "a" * 64,
                                 [{"schema_version": "1.0", "occurrences": [event]}])
    assert document.translations[0]["actual_model"] == "35B"
    assert document.translations[0]["target"] == "正文"
    hashed = dict(event)
    hashed.pop("source")
    hashed["source_sha256"] = hashlib.sha256(b"Body").hexdigest()
    hashed_document = map_stage_capture(_stages([row]), [(200, 800)], "a" * 64,
                                        [{"schema_version": "1.0", "occurrences": [hashed]}])
    assert hashed_document.translations[0]["actual_model"] == "35B"
    assert hashed_document.translations[0]["target"] == "正文"


def test_paperlocale_adapter_preserves_directed_retry_context(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    import paper_auto.engines.paperlocale as adapter_module

    @dataclass(frozen=True)
    class TranslationContext:
        source_language: str
        target_language: str
        domain: object
        reference_policy: str = "preserve"
        reference_segment_ids: frozenset[str] = frozenset()
        repair_feedback: dict = field(default_factory=dict)
        anchor_text: dict = field(default_factory=dict)

    class TranslationProvider:
        pass

    class Translation:
        def __init__(self, id, target, provenance=None):
            self.id, self.target, self.provenance = id, target, provenance

    providers = ModuleType("paperlocale.providers")
    providers.TranslationContext = TranslationContext
    providers.TranslationProvider = TranslationProvider
    base = ModuleType("paperlocale.providers.base")
    base.Translation = Translation
    package = ModuleType("paperlocale")
    package.providers = providers
    domain = ModuleType("paperlocale.domains")
    upstream_domain = object()
    domain.load_domain_pack = lambda _path: upstream_domain
    workflow = ModuleType("paperlocale.workflow")
    workflow.initialize_run = lambda **_kwargs: None
    preserved = ModuleType("paperlocale.preserved_workflow")
    font_policy = ModuleType("paperlocale.font_policy")
    font_policy.FontPolicy = lambda _root: object()

    class CapturingAdapter:
        def __init__(self):
            self.contexts = []

        def translate(self, segments, context):
            self.contexts.append(context)
            return [SimpleNamespace(id=segment.id, target="修复译文", provenance={
                "requested_model": "35B", "actual_model": "35B",
                "route_reason": "preferred_available", "quality_flags": [],
            }) for segment in segments]

        def provenance(self):
            return "index"

    capture = CapturingAdapter()

    def run_preserved(_root, *, provider, **_kwargs):
        class UpstreamContext:
            anchor_text = {"v1": {"text": "fixed anchor"}}
            reference_policy = "preserve"
            reference_segment_ids = frozenset()
            repair_feedback={
                "segment": ("<b1>旧译文</b1>", ("quantity_mismatch",)),
            }

        assert provider.translate([SimpleNamespace(id="segment", source="Energy is 12 MeV.")],
                                  UpstreamContext())[0].target == "修复译文"
        raise PaperLocaleEngineError("unsupported_page_subset", "stop after provider capture")

    preserved.run_preserved = run_preserved
    monkeypatch.setitem(sys.modules, "paperlocale", package)
    monkeypatch.setitem(sys.modules, "paperlocale.providers", providers)
    monkeypatch.setitem(sys.modules, "paperlocale.providers.base", base)
    monkeypatch.setitem(sys.modules, "paperlocale.domains", domain)
    monkeypatch.setitem(sys.modules, "paperlocale.workflow", workflow)
    monkeypatch.setitem(sys.modules, "paperlocale.preserved_workflow", preserved)
    monkeypatch.setitem(sys.modules, "paperlocale.font_policy", font_policy)
    source = tmp_path / "source.pdf"
    source.write_bytes(b"fixture")
    monkeypatch.setattr(adapter_module, "sha256_file", lambda _path: "a" * 64)
    monkeypatch.setattr(adapter_module, "_prepare_domain", lambda _path: tmp_path / "domain")
    context = EngineContext(job_id="retry", source_sha256="a" * 64, work_dir=tmp_path,
                            font_policy={"assets_root": str(tmp_path)})
    with pytest.raises(PaperLocaleEngineError, match="stop after provider capture"):
        PaperLocaleAdapter().run(source, tmp_path / "work", context, capture, Checkpoint())
    forwarded = capture.contexts[0]
    assert forwarded.reference_policy == "preserve"
    assert forwarded.reference_segment_ids == frozenset()
    assert forwarded.repair_feedback == {
        "segment": ("<b1>旧译文</b1>", ("quantity_mismatch",)),
    }
    assert forwarded.anchor_text == {"v1": {"text": "fixed anchor"}}
    assert forwarded.domain is upstream_domain


def test_paperlocale_adapter_reviews_rejections_before_resume(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    import paper_auto.engines.paperlocale as adapter_module

    class TranslationRejected(Exception):
        category = "translation"

        def __init__(self):
            super().__init__("translation rejected")
            self.items = [
                {
                    "id": "segment-ai",
                    "source": "AI methods.",
                    "target": "人工智能方法。",
                    "errors": ["abbreviation 标记缺失"],
                }
            ]

    providers = ModuleType("paperlocale.providers")

    class TranslationContext:
        def __init__(self, **values):
            self.__dict__.update(values)

    providers.TranslationContext = TranslationContext
    providers.TranslationProvider = object
    base = ModuleType("paperlocale.providers.base")
    base.Translation = lambda id, target, provenance=None: SimpleNamespace(
        id=id,
        target=target,
        provenance=provenance,
    )
    package = ModuleType("paperlocale")
    package.providers = providers
    domain = ModuleType("paperlocale.domains")
    domain.load_domain_pack = lambda _path: object()
    workflow = ModuleType("paperlocale.workflow")

    def initialize_run(*, run_dir, **_kwargs):
        (run_dir / "run_manifest.json").write_text(json.dumps({"source_sha256": "a" * 64}))

    workflow.initialize_run = initialize_run
    preserved = ModuleType("paperlocale.preserved_workflow")
    font_policy = ModuleType("paperlocale.font_policy")
    font_policy.FontPolicy = lambda _root: object()
    contracts = ModuleType("paperlocale.contracts")
    contracts.read_jsonl = lambda path: [json.loads(line) for line in path.read_text().splitlines()]
    contracts.write_jsonl_atomic = lambda path, rows: path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
    )
    contracts.validate_translation = lambda source, target, _domain, **_kwargs: (
        [] if "AI" in target else ["abbreviation 标记缺失"]
    )
    pipeline = ModuleType("paperlocale.pipeline")
    pipeline.restored_content_errors = lambda *_args: []
    calls = []

    def run_preserved(root, *, provider, checkpoint_callback=None, **_kwargs):
        calls.append(root)
        if len(calls) == 1:
            (root / "repair_context.json").write_text(json.dumps({"anchors": {}}))
            (root / "translations.jsonl").write_text("")
            (root / "rejected_translations.jsonl").write_text("")
            raise TranslationRejected()
        rows = contracts.read_jsonl(root / "translations.jsonl")
        assert rows[0]["target"] == "人工智能（AI）方法。"
        assert rows[0]["v5_provenance"]["review_evidence"]["actual_model"] == "step-5"
        assert not (root / "rejected_translations.jsonl").exists()
        assert (root / "translation-review-inputs.jsonl").is_file()
        raise PaperLocaleEngineError("unsupported_page_subset", "stop after validated merge")

    preserved.run_preserved = run_preserved
    for name, module in {
        "paperlocale": package,
        "paperlocale.providers": providers,
        "paperlocale.providers.base": base,
        "paperlocale.domains": domain,
        "paperlocale.workflow": workflow,
        "paperlocale.preserved_workflow": preserved,
        "paperlocale.font_policy": font_policy,
        "paperlocale.contracts": contracts,
        "paperlocale.pipeline": pipeline,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    source = tmp_path / "source.pdf"
    source.write_bytes(b"fixture")
    monkeypatch.setattr(adapter_module, "sha256_file", lambda _path: "a" * 64)
    monkeypatch.setattr(adapter_module, "_prepare_domain", lambda _path: tmp_path / "domain")
    reviewed = []

    def review(rows, validate):
        reviewed.extend(rows)
        assert validate(rows[0], rows[0]["target"])
        assert not validate(rows[0], "人工智能（AI）方法。")
        return [
            {
                **rows[0],
                "target": "人工智能（AI）方法。",
                "errors": [],
                "v5_provenance": {"review_evidence": {"actual_model": "step-5"}},
            }
        ]

    context = EngineContext(
        job_id="review",
        source_sha256="a" * 64,
        work_dir=tmp_path,
        font_policy={"assets_root": str(tmp_path)},
        translation_reviewer=review,
    )
    with pytest.raises(PaperLocaleEngineError, match="stop after validated merge"):
        PaperLocaleAdapter().run(source, tmp_path / "work", context, Provider(), Checkpoint())
    assert len(calls) == 2
    assert len(reviewed) == 1


def test_adapter_restores_provider_rows_before_run_preserved(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    import paper_auto.engines.paperlocale as adapter_module

    providers = ModuleType("paperlocale.providers")
    providers.TranslationContext = object
    providers.TranslationProvider = object
    base = ModuleType("paperlocale.providers.base")
    base.Translation = object
    package = ModuleType("paperlocale")
    package.providers = providers
    domain = ModuleType("paperlocale.domains")
    domain.load_domain_pack = lambda _path: object()
    workflow = ModuleType("paperlocale.workflow")
    workflow.initialize_run = lambda **_kwargs: None
    preserved = ModuleType("paperlocale.preserved_workflow")
    font_policy = ModuleType("paperlocale.font_policy")
    font_policy.FontPolicy = lambda _root: object()

    def run_preserved(root, **_kwargs):
        rows = [json.loads(line) for line in (root / "segments.jsonl").read_text().splitlines()]
        translations = [json.loads(line) for line in (root / "translations.jsonl").read_text().splitlines()]
        assert rows == [{"id": "raw-segment", "source": "Raw source."}]
        assert translations[0]["id"] == "raw-segment"
        assert translations[0]["target"] == "原始译文。"
        raise PaperLocaleEngineError("unsupported_page_subset", "stop after restore")

    preserved.run_preserved = run_preserved
    for name, module in {
        "paperlocale": package,
        "paperlocale.providers": providers,
        "paperlocale.providers.base": base,
        "paperlocale.domains": domain,
        "paperlocale.workflow": workflow,
        "paperlocale.preserved_workflow": preserved,
        "paperlocale.font_policy": font_policy,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    source = tmp_path / "source.pdf"
    source.write_bytes(b"source")
    monkeypatch.setattr(adapter_module, "sha256_file", lambda _path: "a" * 64)
    monkeypatch.setattr(adapter_module, "_prepare_domain", lambda _path: tmp_path / "domain")
    monkeypatch.setattr(adapter_module, "_callback_supported", lambda: True)
    work = tmp_path / "work"
    root = work / "paperlocale"
    (root / "native-ir").mkdir(parents=True)
    (root / "segments.jsonl").write_text('{"segment_id":"raw-segment","source":"Raw source."}\n')
    (root / "translations.jsonl").write_text('{"segment_id":"raw-segment","target":"原始译文。"}\n')
    raw_segments = '{"id":"raw-segment","source":"Raw source."}\n'
    raw_translations = '{"id":"raw-segment","source":"Raw source.","target":"原始译文。"}\n'
    (root / "native-ir" / "upstream-segments.jsonl").write_text(raw_segments)
    (root / "native-ir" / "upstream-translations.jsonl").write_text(raw_translations)
    (root / "run_manifest.json").write_text(json.dumps({"source_sha256": "a" * 64,
                                                        "status": "collected"}))
    context = EngineContext(job_id="restore", source_sha256="a" * 64, work_dir=work,
                            font_policy={"assets_root": str(tmp_path)})
    with pytest.raises(PaperLocaleEngineError, match="stop after restore"):
        PaperLocaleAdapter().run(source, work, context, Provider(), Checkpoint())
    assert (root / "segments.jsonl").read_text() == raw_segments
    assert (root / "translations.jsonl").read_text() == raw_translations


def test_upstream_inputs_survive_canonical_overwrite(tmp_path):
    root = tmp_path / "paperlocale"
    root.mkdir()
    raw_segments = '{"id":"segment-1","source":"Soil moisture."}\n'
    raw_translations = '{"id":"segment-1","source":"Soil moisture.","target":"土壤湿度。"}\n'
    (root / "segments.jsonl").write_text(raw_segments)
    (root / "translations.jsonl").write_text(raw_translations)
    _archive_upstream_inputs(root)
    canonical = ('{"segment_id":"segment-1","occurrence_id":"occurrence-1",'
                 '"document_sha256":"' + "a" * 64 + '"}\n')
    (root / "segments.jsonl").write_text(canonical)
    (root / "translations.jsonl").write_text(canonical)
    _restore_upstream_inputs(root)
    assert (root / "segments.jsonl").read_text() == raw_segments
    assert (root / "translations.jsonl").read_text() == raw_translations
    # A still-valid provider checkpoint is never replaced by an older archive.
    (root / "segments.jsonl").write_text('{"id":"new-segment","source":"New source."}\n')
    _restore_upstream_inputs(root)
    assert (root / "segments.jsonl").read_text() == '{"id":"new-segment","source":"New source."}\n'


def test_resume_manifest_rebinds_paths_and_rejects_stale_qa(tmp_path):
    root = tmp_path / "current" / "paperlocale"
    root.mkdir(parents=True)
    source = tmp_path / "prepared.pdf"
    source.write_bytes(b"source")
    source_sha = sha256_file(source)
    rendered = root / "render_output" / "translated.pdf"
    rendered.parent.mkdir()
    rendered.write_bytes(b"translated")
    manifest = {
        "source_sha256": source_sha,
        "rendered_sha256": sha256_file(rendered),
        "status": "qa_generated",
        "source_pdf": str(tmp_path / "old" / "prepared.pdf"),
        "rendered_pdf": str(tmp_path / "old" / "translated.pdf"),
        "segments_path": str(tmp_path / "old" / "segments.jsonl"),
        "translations_path": str(tmp_path / "old" / "translations.jsonl"),
        "collect_output_dir": str(tmp_path / "old" / "collect_output"),
        "render_output_dir": str(tmp_path / "old" / "render_output"),
        "qa_output_dir": str(tmp_path / "old" / "qa"),
        "layout_plan": str(tmp_path / "old" / "layout_plan.json"),
        "preservation_report": str(tmp_path / "old" / "preservation_report.json"),
        "qa_report": str(tmp_path / "old" / "qa" / "qa_report.json"),
    }
    path = root / "run_manifest.json"
    path.write_text(json.dumps(manifest))
    _rebind_resume_manifest(root, source, source_sha)
    rebound = json.loads(path.read_text())
    assert rebound["source_pdf"] == str(source)
    assert rebound["rendered_pdf"] == str(rendered)
    assert rebound["segments_path"] == str(root / "segments.jsonl")
    assert rebound["translations_path"] == str(root / "translations.jsonl")
    assert rebound["collect_output_dir"] == str(root / "collect_output")
    assert rebound["render_output_dir"] == str(root / "render_output")
    assert rebound["qa_output_dir"] == str(root / "qa")
    assert rebound["layout_plan"] == str(root / "layout_plan.json")
    assert rebound["preservation_report"] == str(root / "preservation_report.json")
    assert rebound["status"] == "rendered"
    assert "qa_report" not in rebound


def test_resume_manifest_keeps_valid_qa_and_rejects_wrong_source(tmp_path):
    root = tmp_path / "paperlocale"
    root.mkdir()
    source = tmp_path / "prepared.pdf"
    source.write_bytes(b"source")
    source_sha = sha256_file(source)
    rendered = root / "render_output" / "translated.pdf"
    rendered.parent.mkdir()
    rendered.write_bytes(b"translated")
    report = {
        "errors": [],
        "source_sha256": source_sha,
        "translated_sha256": sha256_file(rendered),
    }
    qa_report = root / "qa" / "qa_report.json"
    qa_report.parent.mkdir()
    qa_report.write_text(json.dumps(report))
    manifest = {
        "source_sha256": source_sha,
        "rendered_sha256": report["translated_sha256"],
        "status": "qa_generated",
        "source_pdf": str(source),
        "rendered_pdf": str(tmp_path / "old.pdf"),
        "qa_output_dir": str(tmp_path / "old-qa"),
        "qa_report": str(tmp_path / "old-qa" / "qa_report.json"),
    }
    path = root / "run_manifest.json"
    path.write_text(json.dumps(manifest))
    _rebind_resume_manifest(root, source, source_sha)
    rebound = json.loads(path.read_text())
    assert rebound["status"] == "qa_generated"
    assert rebound["rendered_pdf"] == str(rendered)
    assert rebound["qa_output_dir"] == str(root / "qa")
    assert rebound["qa_report"] == str(qa_report)
    with pytest.raises(PaperLocaleEngineError, match="source SHA"):
        _rebind_resume_manifest(root, source, "0" * 64)


def test_paragraph_preflight_measures_each_selected_font(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "vendor" / "paperlocale" / "0.8.19" / "src"))
    from paperlocale.font_policy import FontPolicy
    from paperlocale.paragraph_layout import fit_paragraph

    policy = FontPolicy(root / "assets" / "fonts")
    unit = {
        "id": "mixed-script",
        "source": "AI 计算方法。",
        "anchors": [],
        "frames": [
            {
                "page": 1,
                "rect": [0, 0, 300, 100],
                "size": 10,
                "bold": False,
                "leading": 12,
                "weight": 1,
                "indent": 0,
                "font_style": {"serif": True},
            }
        ],
    }
    target = "AI 计算方法。"
    placements = fit_paragraph(unit, target, fitz.Font("helv"), 10, None, font_policy=policy)
    expected = "AI计算方法。"
    assert "".join(row["target"] for row in placements) == expected
    assert {row["font"]["name"] for row in placements} == {
        "NotoSerif-Regular.ttf",
        "SourceHanSerifCN-Regular.ttf",
    }


def test_policy_font_subsets_embed_glyphs_missing_from_default_face(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "vendor" / "paperlocale" / "0.8.19" / "src"))
    from paperlocale.domains import load_domain_pack
    from paperlocale.font_policy import FontPolicy
    from paperlocale.preserved_workflow import run_preserved
    from paperlocale.providers import Translation, TranslationProvider
    from paperlocale.workflow import initialize_run

    source = tmp_path / "source.pdf"
    with fitz.open() as document:
        page = document.new_page(width=600, height=800)
        page.insert_text((72, 100), "The result is marked with a cross: ✗.",
                          fontname="tiro", fontsize=12)
        document.save(source)
    run = tmp_path / "run"
    initialize_run(source_pdf=source, run_dir=run, source_language="en", target_language="zh-CN")

    class CrossProvider(TranslationProvider):
        def translate(self, segments, context):
            return [Translation(segment.id, "结果用叉号标记：✗。") for segment in segments]

    default_face = root / "assets/fonts/SourceHanSerifCN-Regular.ttf"
    assert not fitz.Font(fontfile=str(default_face)).has_glyph(ord("✗"))
    monkeypatch.setattr("paperlocale.layout_detection.detect_regions", lambda *_a, **_k: [])
    result = run_preserved(
        run, provider=CrossProvider(), domain=load_domain_pack("ecology"),
        plan_path=None, font_file=default_face, paragraph=True, dpi=72,
        font_policy=FontPolicy(root / "assets/fonts"), generate_qa=False,
    )
    assert result["status"] == "rendered"
    with fitz.open(result["rendered_pdf"]) as document:
        assert "✗" in document[0].get_text()
    report = json.loads((run / "preservation_report.json").read_text())
    assert any(face["name"] == "LXGWWenKai-Regular.1.520.ttf" for face in report["font_runs"])


def test_nonpainting_duplicate_does_not_block_paragraph_layout(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "vendor" / "paperlocale" / "0.8.19" / "src"))
    from paperlocale.font_policy import FontPolicy
    from paperlocale.paragraph_layout import fit_paragraph
    from paperlocale.preserved_workflow import _source_layout_obstacles

    source = tmp_path / "hidden-duplicate.pdf"
    with fitz.open() as document:
        page = document.new_page(width=400, height=500)
        page.insert_text((50, 200), "soil moisture", fontname="tiro", fontsize=10)
        page.insert_text(
            (48, 198),
            "soil moisture",
            fontfile=str(root / "assets/fonts/SourceHanSerifCN-Regular.ttf"),
            fontsize=9.1854,
            render_mode=3,
        )
        document.save(source)

    def region(span, reason):
        chars = [
            {"text": chr(code), "origin": list(origin), "rect": list(rect)}
            for code, _, origin, rect in span["chars"]
            if code >= 0
        ]
        bounds = fitz.Rect(chars[0]["rect"])
        for char in chars[1:]:
            bounds |= fitz.Rect(char["rect"])
        return {
            "page": 1,
            "rect": list(bounds),
            "preserve_reason": reason,
            "parts": [{"chars": chars}],
        }

    with fitz.open(source) as document:
        traces = document[0].get_texttrace()
    hidden = next(span for span in traces if span["type"] == 3)
    visible = next(span for span in traces if span["type"] == 0)
    hidden_region = region(hidden, "nonpainting-text")
    visible_region = region(visible, "nonpainting-text")
    unit = {
        "id": "hidden-duplicate",
        "source": "soil moisture",
        "anchors": [],
        "frames": [
            {
                "page": 1,
                "rect": visible_region["rect"],
                "size": 10,
                "bold": False,
                "leading": 12,
                "weight": 1,
                "indent": 0,
                "font_style": {"serif": True},
            }
        ],
    }
    policy = FontPolicy(root / "assets" / "fonts")
    font = policy.select({"serif": True}, "中").font
    obstacles = _source_layout_obstacles(source, [hidden_region])
    assert obstacles == {}
    unit["frames"][0]["obstacles"] = obstacles.get(1, [])
    placements = fit_paragraph(unit, "土壤湿度。", font, 8, None, font_policy=policy)
    assert "".join(row["target"] for row in placements) == "土壤湿度。"

    # The same label cannot exempt glyphs that are actually painted.
    assert _source_layout_obstacles(source, [visible_region])[1]


def test_blank_figure_background_does_not_block_heading_layout(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "vendor" / "paperlocale" / "0.8.19" / "src"))
    from paperlocale.font_policy import FontPolicy
    from paperlocale.paragraph_layout import fit_paragraph
    from paperlocale.preserved_workflow import _source_layout_obstacles

    source = tmp_path / "figure-background.pdf"
    with fitz.open() as document:
        page = document.new_page(width=400, height=500)
        page.insert_text((50, 60), "(a) PolicyTraj construction", fontsize=10)
        page.draw_rect(fitz.Rect(40, 70, 380, 300), fill=(1, 1, 1), color=None)
        page.draw_rect(fitz.Rect(100, 150, 120, 170), fill=(.2, .4, .6), color=None)
        document.save(source)
    region = {"page": 1, "kind": "figure", "rect": [40, 70, 380, 300]}
    obstacles = _source_layout_obstacles(source, [region])[1]
    assert not any(fitz.Rect(box).intersects(fitz.Rect(50, 45, 250, 65)) for box in obstacles)
    assert any(fitz.Rect(box).intersects(fitz.Rect(100, 150, 120, 170)) for box in obstacles)
    unit = {
        "id": "heading", "source": "(a) PolicyTraj construction", "anchors": [],
        "frames": [{"page": 1, "rect": [50, 45, 250, 65], "size": 10,
                    "bold": True, "leading": 12, "weight": 1, "indent": 0,
                    "font_style": {"serif": True, "bold": True}}],
    }
    unit["frames"][0]["obstacles"] = [
        box for box in obstacles if fitz.Rect(box).intersects(fitz.Rect(unit["frames"][0]["rect"]))]
    policy = FontPolicy(root / "assets" / "fonts")
    placements = fit_paragraph(unit, "(a) PolicyTraj构建", policy.select({"serif": True}, "中").font,
                               8, None, font_policy=policy)
    assert "".join(row["target"] for row in placements) == "(a) PolicyTraj构建"


def test_stage0_synthetic_paragraph_adapters(tmp_path):
    base = Path(os.environ.get("PAPER_AUTO_FIXTURES_DIR", Path.home() / ".local/state/paper-auto-v5/stage0/paperlocale-fixtures"))
    if not (base / "native.pdf").is_file():
        pytest.skip("Stage0 fixtures are not installed")
    pytest.importorskip("paperlocale")
    for name in ("native", "columns", "multipage"):
        source = base / f"{name}.pdf"
        work = tmp_path / name
        checkpoint = Checkpoint()
        result = PaperLocaleAdapter().run(source, work, EngineContext(
            job_id=f"smoke-{name}", source_sha256=sha256_file(source), work_dir=work,
            font_policy={"dpi": 72}), Provider(), checkpoint)
        assert result.mono.is_file() and result.dual.is_file()
        assert result.document.segments and result.document.translations
        assert all(row["actual_model"] == "35B" for row in result.document.translations)
        with fitz.open(result.dual) as pdf:
            assert len(pdf) > 0
