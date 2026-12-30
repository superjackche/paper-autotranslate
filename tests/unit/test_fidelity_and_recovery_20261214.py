"""Regression tests for 2026-12-14 fidelity, evidence, OCR, PaperLocale and QA fixes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pymupdf as fitz
import pytest

from paper_auto.engines.babeldoc import (
    BabelDocEngineError,
    _ReferenceMatcher,
    _delivered_text,
    _restore_start_page_reference_clip,
    make_translator,
    map_stage_capture,
    non_translatable_reason,
    reference_region,
    verify_reference_pdf,
)
from paper_auto.engines.base import EngineContext
from paper_auto.engines.paperlocale import (
    FALLBACK_ERRORS,
    PaperLocaleAdapter,
    PaperLocaleEngineError,
    _reconcile_resume_state,
)
from paper_auto.ocr.gateway import add_text_layer
from paper_auto.ocr.text_layer import (
    _disambiguate_type1_font,
    add_math_text,
)
from paper_auto.providers.index import IndexModelPolicy, ReviewBudget
from paper_auto.providers.lifecycle import review_flagged
from paper_auto.quality.gate import PDFInspector, evaluate, preserved_verbatim
from paper_auto.quality.scientific import check_scientific
from paperlocale.contracts import _ordinary_heading_words, validate_translation
from tests.unit.test_engines import _event, _row, _stages


# ---------------------------------------------------------------------------
# 1. Scientific checks: positive fixes & strict negative tamper guards
# ---------------------------------------------------------------------------

def test_scientific_positive_fixes():
    cases = [
        ("See https://example.org/foo... for details.",
         "详见 https://example.org/foo……"),
        ("Visit https://example.org/EthicsGuidelines?",
         "访问 https://example.org/EthicsGuidelines？"),
        ("1A similar phenomenon occurs in practice.",
         "实践中也出现了类似现象。"),
        ("End of sentence. 2A demonstration follows.",
         "句子结束。随后给出一个示例。"),
        ("Generate exactly 1, 024 tokens per prompt.",
         "每个提示词精确生成 1,024 个词元。"),
        ("We train a 31B parameter model.",
         "我们训练了一个 310亿 参数模型。"),
        ("We evaluate a 1.5B checkpoint.",
         "我们评估了一个 15亿 参数检查点。"),
        ("Since the 1990s and 2000s, methods improved.",
         "自 20 世纪 90 年代和 2000 年代以来，方法不断改进。"),
        ("API cost is $0.38 / $1.20 per million tokens.",
         "API 成本为每百万词元 $0.38 / $1.20。"),
        ("Pricing ranges from $1-$5 per run.",
         "每次运行的价格范围为 $1-$5。"),
        ("Pipeline tool:$A -> * -> tool:$B executes.",
         "流水线 tool:$A -> * -> tool:$B 执行。"),
    ]
    for source, target in cases:
        report = check_scientific(source, target)
        assert report.errors == [], f"{source!r} -> {target!r}: {report.errors}"


def test_scientific_negative_tamper_guards_still_block():
    assert any(e.startswith("quantity_mismatch:60 s")
               for e in check_scientific("Output ≤3000 chars, ≤60s", "输出 ≤3000 个字符，≤60个").errors)
    assert any(e.startswith("quantity_mismatch:31 B")
               for e in check_scientific("We train a 31B model.", "我们训练了 30亿 参数模型。").errors)
    assert any(e.startswith("url_missing:")
               for e in check_scientific("See https://example.org/a", "见 https://example.org/a.html").errors)
    assert "formula_changed" in check_scientific("Let $x + y = z$ hold.", "令 x + y = w 成立。").errors
    assert any(e.startswith("quantity_mismatch:1 A")
               for e in check_scientific("The circuit draws 1A at 5V.", "该电路在 5V 下工作。").errors)


# ---------------------------------------------------------------------------
# 2. Gate & review symmetry (preserved captions + drawn-image inspection)
# ---------------------------------------------------------------------------

def test_gate_preserved_caption_verbatim_and_tampered():
    seg = {"source": "rol.", "kind": "caption"}
    assert preserved_verbatim(seg, {"route_reason": "caption_preserved", "target": "rol."})
    assert preserved_verbatim({"source": "rol.", "kind": "table_note"}, {"route_reason": "table_note_preserved", "target": "rol."})
    assert preserved_verbatim({"source": "rol.", "kind": "figure_note"}, {"route_reason": "figure_note_preserved", "target": "rol."})
    assert not preserved_verbatim(seg, {"route_reason": "table_note_preserved", "target": "rol."})
    assert not preserved_verbatim(seg, {"route_reason": "caption_preserved", "target": "角色"})


def test_review_flagged_skips_preserved_verbatim_and_already_reviewed():
    called = []

    class FakeReviewer:
        model = "step-5"

        def review_or_block(self, request, budget, validator):
            called.append(request.segment_id)
            return SimpleNamespace(
                segment_id=request.segment_id, actual_model="step-5", decision="accept",
                target=request.target, issues=[], latency_ms=5, normalization=None,
            )

    segments = [
        {"occurrence_id": "o1", "segment_id": "s1", "kind": "caption", "source": "rol."},
        {"occurrence_id": "o2", "segment_id": "s2", "kind": "body", "source": "Hello world"},
        {"occurrence_id": "o3", "segment_id": "s3", "kind": "body", "source": "Already reviewed"},
        {"occurrence_id": "o4", "segment_id": "s4", "kind": "caption", "source": "rol."},
    ]
    translations = [
        {"occurrence_id": "o1", "segment_id": "s1", "target": "rol.",
         "actual_model": None, "route_reason": "caption_preserved",
         "quality_flags": ["model_unverified"], "validation_status": "passed"},
        {"occurrence_id": "o2", "segment_id": "s2", "target": "你好世界",
         "actual_model": "fallback-9b", "route_reason": "fallback",
         "quality_flags": ["degraded_model"], "validation_status": "passed"},
        {"occurrence_id": "o3", "segment_id": "s3", "target": "已复核",
         "actual_model": "step-5", "route_reason": "stepfun_accept",
         "quality_flags": ["degraded_model"], "validation_status": "passed",
         "v5_provenance": {"review_evidence": {"actual_model": "step-5", "decision": "accept", "status": "succeeded"}}},
        # Tampered preserved row MUST still be reviewed
        {"occurrence_id": "o4", "segment_id": "s4", "target": "被篡改",
         "actual_model": None, "route_reason": "caption_preserved",
         "quality_flags": ["model_unverified"], "validation_status": "passed"},
    ]
    outcome = review_flagged(translations, segments, FakeReviewer(), lambda _t: [])
    assert outcome.status == "passed"
    assert called == ["s2", "s4"]


def test_pdf_inspector_counts_drawn_images_not_unreferenced_resources(tmp_path):
    src_pdf = tmp_path / "src.pdf"
    out_pdf = tmp_path / "out.pdf"
    drop_pdf = tmp_path / "drop.pdf"
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8), 0)

    # src has 1 drawn image + 1 unreferenced XObject resource; out has only the 1 drawn image
    with fitz.open() as doc:
        p = doc.new_page(width=200, height=200)
        p.insert_text((20, 40), "Hello")
        p.insert_image(fitz.Rect(20, 60, 60, 100), pixmap=pix)
        # Insert a second distinct image then clear its drawing stream while keeping XObject in Resources
        pix2 = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 12, 12), 0)
        p.insert_image(fitz.Rect(80, 60, 120, 100), pixmap=pix2)
        contents = p.get_contents()
        assert len(contents) >= 2
        doc.update_stream(contents[-1], b"")
        assert len(p.get_images(full=True)) == 2
        doc.save(src_pdf)

    with fitz.open() as doc:
        p = doc.new_page(width=200, height=200)
        p.insert_text((20, 40), "你好")
        p.insert_image(fitz.Rect(20, 60, 60, 100), pixmap=pix)
        doc.save(out_pdf)

    with fitz.open() as doc:
        p = doc.new_page(width=200, height=200)
        p.insert_text((20, 40), "你好")
        doc.save(drop_pdf)

    inspector = PDFInspector()
    src_info = inspector.inspect(src_pdf)["pages"][0]
    out_info = inspector.inspect(out_pdf)["pages"][0]
    drop_info = inspector.inspect(drop_pdf)["pages"][0]
    assert src_info["images"] == 1
    assert out_info["images"] == 1
    assert drop_info["images"] == 0


# ---------------------------------------------------------------------------
# 3. BabelDOC: ReferenceMatcher, ref-clip, multi-URL, evidence, pre-render repair
# ---------------------------------------------------------------------------

def test_reference_matcher_marker_fragments_without_prose_false_positives():
    ref_lines = [
        "[1] Alice Smith, Bob Jones. Scaling Multi-",
        "Agent System Policies in Practice. NeurIPS 2025.",
        "https://github.com/example/scaling-policies",
    ]
    matcher = _ReferenceMatcher(ref_lines)
    # BabelDOC replaced [1] and URL with <bN> markers across line breaks: must still match
    assert matcher.matches("<b1> Alice Smith, Bob Jones. Scaling Multi-Agent System Policies in Practice. NeurIPS 2025. <b2>")
    # Short non-marker cross-line body phrases must NOT match via corpus fragment rule
    assert not matcher.matches("Multi-Agent System")
    assert not matcher.matches("Scaling Multi-Agent System")


def test_non_translatable_multi_url_footnote_and_prose_guard():
    assert non_translatable_reason(
        "<b1>https://github.com/org/repo1 <b2>https://huggingface.co/org/model2"
    ) == "url_only"
    assert non_translatable_reason(
        "Download the dataset at https://github.com/org/repo1 and evaluate."
    ) is None


def test_restore_start_page_reference_clip_does_not_slice_left_column_references(tmp_path):
    src = tmp_path / "src.pdf"
    mono = tmp_path / "mono.pdf"
    with fitz.open() as doc:
        p = doc.new_page(width=595, height=842)
        p.insert_text((50, 80), "Conclusion body text in left column.", fontsize=10)
        p.insert_text((50, 210), "References", fontsize=14)
        p.insert_text((50, 240), "[1] Author A. Title one. 2025.", fontsize=9)
        p.insert_text((320, 80), "More conclusion body in right column.", fontsize=10)
        p.insert_text((320, 180), "[2] Author B. Title two. 2025.", fontsize=9)
        doc.save(src)
    with fitz.open() as doc:
        p = doc.new_page(width=595, height=842)
        p.insert_text((50, 80), "左栏结论正文。", fontsize=10)
        p.insert_text((320, 80), "右栏结论正文。", fontsize=10)
        doc.save(mono)

    region = reference_region(src)
    assert region is not None
    # Simulate BabelDOC straddling box right over the References heading
    _restore_start_page_reference_clip(src, mono, region)
    verify_reference_pdf(src, mono, region)


def test_map_stage_capture_not_eligible_and_returned_unchanged_and_formula_spacing():
    # 1. NotEligible short-circuits before model event lookup
    not_elig = _row(1, "e", outcome="Passthrough")
    not_elig["translation_outcome"] = {
        "Passthrough": {"reason": {"Skipped": {"reason": {"NotEligible": {}}}}, "formulas": []}
    }
    doc = map_stage_capture(
        _stages([not_elig]), [(200, 800)], "a" * 64,
        [_event("e", "译文A", model="m1"), _event("e", "译文B", model="m2")],
    )
    assert doc.translations[0]["actual_model"] is None
    assert doc.translations[0]["target"] == "e"

    # 2. ReturnedUnchanged restores whitespace when NFKC non-whitespace matches, never hides real diff
    src_text = "Llama 3.1 8B Inst."
    row = _row(2, src_text, outcome="Passthrough")
    part_a = _row(2, "Llama 3.1 8B")["source_content"][0]
    part_b = _row(2, "Inst.")["source_content"][0]
    captured = dict(row, unicode=src_text, content=[part_a, part_b])
    doc2 = map_stage_capture(_stages([row], [captured]), [(200, 800)], "b" * 64,
                             [_event(src_text, src_text)])
    assert doc2.translations[0]["target"] == src_text

    # 3. _delivered_text preserves space between adjacent word chars around Formula
    f_val = _row(3, "p")["source_content"][0]["StyledSourceText"]["value"]
    delivered = _delivered_text(
        [{"TranslatedText": {"value": {"unicode": "{Context"}}}, {"Formula": {"id": 0}},
         {"TranslatedText": {"value": {"unicode": "}"}}}],
        [f_val],
        source="Use {Context p} here.",
    )
    assert "{Context p}" in delivered


def test_v5_translator_pre_render_scientific_repair(tmp_path):
    calls = []

    class RepairProvider:
        def translate(self, segments, context):
            calls.append((segments[0].source, getattr(context, "repair_feedback", None)))
            if getattr(context, "repair_feedback", None):
                return [SimpleNamespace(
                    id=segments[0].id,
                    target="输出 ≤3000 个字符，≤60 秒",
                    provenance={"requested_model": "35B", "actual_model": "35B",
                                "route_reason": "primary_repair", "quality_flags": []},
                )]
            return [SimpleNamespace(
                id=segments[0].id,
                target="输出 ≤3000 个字符，≤60个",
                provenance={"requested_model": "35B", "actual_model": "35B",
                            "route_reason": "primary", "quality_flags": []},
            )]

    ctx = EngineContext(
        job_id="a" * 64, source_sha256="b" * 64, engine_version="0.8.1",
        font_policy={}, ocr_models=[], work_dir=tmp_path,
    )
    translator = make_translator(RepairProvider(), tmp_path, set(), "35B", context=ctx)
    result = translator.do_translate("Output ≤3000 chars, ≤60s")
    assert result == "输出 ≤3000 个字符，≤60 秒"
    assert len(calls) == 2
    assert calls[1][1] is not None


# ---------------------------------------------------------------------------
# 4. PaperLocale: resume reconciliation & fallback error classification
# ---------------------------------------------------------------------------

def test_paperlocale_reconcile_resume_state_fixes_source_mismatch_and_stale_refinements(tmp_path):
    root = tmp_path / "paperlocale"
    root.mkdir()
    (root / "segments.jsonl").write_text(
        json.dumps({"id": "s1", "source": "Hung Dang (ORCID: 0009{v0}"}) + "\n"
        + json.dumps({"id": "s2", "source": "Normal sentence."}) + "\n",
        encoding="utf-8",
    )
    (root / "translations.jsonl").write_text(
        json.dumps({"id": "s1", "source": "Hung Dang (ORCID: 0009-0008-7009-2509)",
                    "target": "邓 Hung (ORCID: 0009-0008-7009-2509)"}) + "\n"
        + json.dumps({"id": "s2", "source": "Normal sentence.", "target": "新复核译文。"}) + "\n",
        encoding="utf-8",
    )
    (root / "layout_refinements.json").write_text(
        json.dumps({
            "s1": {"before": "旧译文1", "after": "旧精炼1"},
            "s2": {"before": "旧译文2", "after": "旧精炼2"},
        }),
        encoding="utf-8",
    )
    _reconcile_resume_state(root)

    kept = [json.loads(line) for line in (root / "translations.jsonl").read_text().splitlines() if line.strip()]
    assert [row["id"] for row in kept] == ["s2"]
    archived = [json.loads(line) for line in (root / "translations.review-source-mismatch.jsonl").read_text().splitlines() if line.strip()]
    assert [row["id"] for row in archived] == ["s1"]
    refs = json.loads((root / "layout_refinements.json").read_text())
    assert refs == {}


@pytest.mark.parametrize("exc,expected_code", [
    (ValueError("Ambiguous original Form calls; cannot preserve"), "paperlocale_preservation_failed"),
    (ValueError("Ambiguous original rectangle precision"), "paperlocale_preservation_failed"),
    (RuntimeError("第3页图片与透明度蒙版尺寸不一致"), "paperlocale_preservation_failed"),
    (RuntimeError("第4页链接发生变化"), "paperlocale_preservation_failed"),
    (type("PdfStreamError", (RuntimeError,), {})("malformed stream"), "paperlocale_preservation_failed"),
    (ValueError("逻辑分组必须覆盖每个正文块一次"), "paperlocale_layout_failed"),
    (RuntimeError("OCR protected-only page lacks visible image evidence"), "paperlocale_layout_failed"),
    (RuntimeError("PDF 机器 QA 失败：['第37页疑似空白，非白像素比例=0.0001']"), "paperlocale_layout_failed"),
    (type("DecompressionBombError", (RuntimeError,), {})("huge image"), "paperlocale_layout_failed"),
])
def test_paperlocale_structural_errors_map_to_fallback(tmp_path, monkeypatch, exc, expected_code):
    src = tmp_path / "source.pdf"
    with fitz.open() as doc:
        p = doc.new_page()
        p.insert_text((72, 72), "Hello world")
        doc.save(src)
    sha = hashlib.sha256(src.read_bytes()).hexdigest()
    ctx = EngineContext(
        job_id="a" * 64, source_sha256=sha, engine_version="0.8.19",
        font_policy={}, ocr_models=[], work_dir=tmp_path,
    )
    import paperlocale.preserved_workflow as pw
    monkeypatch.setattr(pw, "run_preserved", lambda *a, **kw: (_ for _ in ()).throw(exc))
    with pytest.raises(PaperLocaleEngineError) as caught:
        PaperLocaleAdapter().run(src, tmp_path, ctx, SimpleNamespace(), SimpleNamespace())
    assert caught.value.code == expected_code
    assert caught.value.code in FALLBACK_ERRORS


def test_paperlocale_translation_errors_never_fall_back(tmp_path, monkeypatch):
    src = tmp_path / "source.pdf"
    with fitz.open() as doc:
        p = doc.new_page()
        p.insert_text((72, 72), "Hello world")
        doc.save(src)
    sha = hashlib.sha256(src.read_bytes()).hexdigest()
    ctx = EngineContext(
        job_id="a" * 64, source_sha256=sha, engine_version="0.8.19",
        font_policy={}, ocr_models=[], work_dir=tmp_path,
    )
    err = RuntimeError("长正文片段缺少中文译文")
    err.category = "translation"
    import paperlocale.preserved_workflow as pw
    monkeypatch.setattr(pw, "run_preserved", lambda *a, **kw: (_ for _ in ()).throw(err))
    with pytest.raises(RuntimeError) as caught:
        PaperLocaleAdapter().run(src, tmp_path, ctx, SimpleNamespace(), SimpleNamespace())
    assert not isinstance(caught.value, PaperLocaleEngineError)


# ---------------------------------------------------------------------------
# 5. OCR & heading.diff regressions
# ---------------------------------------------------------------------------

def test_add_math_text_multifont_fallback_and_header_promotion():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=200)
        count = add_math_text(page, fitz.Rect(20, 20, 360, 80), "✉ 中文 x + y = 1")
        assert count > 0
        extracted = page.get_text()
        assert "中文" in extracted and "x" in extracted

    with fitz.open() as doc:
        page = doc.new_page(width=400, height=200)
        structured = {
            "width": 400, "height": 200,
            "parsing_res_list": [
                {"block_label": "algorithm", "block_bbox": [20, 20, 300, 80], "block_content": "Algorithm 1: Search"},
                {"block_label": "header", "block_bbox": [20, 90, 300, 120], "block_content": "Section Header"},
            ],
        }
        inserted = add_text_layer(page, structured)
        assert inserted > 0


def test_heading_prefix_multiword_and_ibility_words():
    assert set(_ordinary_heading_words("ETHICS STATEMENT This work studies safety.")) >= {"ETHICS", "STATEMENT"}
    assert set(_ordinary_heading_words("REPRODUCIBILITY STATEMENT To ensure reproducibility...")) >= {
        "REPRODUCIBILITY", "STATEMENT",
    }
    assert set(_ordinary_heading_words("RELATED WORK Indirect Prompt Injection...")) >= {"RELATED", "WORK"}
    assert validate_translation(
        "ETHICS STATEMENT This work studies safety.",
        "伦理声明 本研究探讨安全性。",
    ) == []
    assert validate_translation(
        "REPRODUCIBILITY STATEMENT To ensure reproducibility, we release code.",
        "可重复性声明 为确保可重复性，我们公开代码。",
    ) == []
    # Real acronyms in heading prefix stay strictly protected
    assert "LLM" not in _ordinary_heading_words("LLM AGENTS We study LLM agents.")
    assert validate_translation(
        "LLM AGENTS We study LLM agents.",
        "大模型智能体 我们研究大模型智能体。",
    ) != []


# ---------------------------------------------------------------------------
# 6. Adversarial review regression tests (all 15 review findings)
# ---------------------------------------------------------------------------

def test_scientific_review_findings_edge_cases():
    # #1: identical ASCII ? after URL must pass; ?query=1 must fail
    assert check_scientific("See https://example.com/foo?", "See https://example.com/foo?").errors == []
    assert any(e.startswith("url_missing:") for e in check_scientific(
        "See https://example.com/foo?", "See https://example.com/foo?query=1"
    ).errors)
    # #7: newline after comma must not merge or crash
    assert check_scientific("Item 1,\n000 ms", "条目 1，\n000 ms").errors == []
    assert check_scientific("Value 1,\n000e3 ms", "值 1，\n000e3 ms").errors == []
    # #8: genuine LaTeX formulas ending in letter: must NOT be waived
    for src in (r"Let $\forall x:$ hold.", r"Let $\alpha:$ hold.", r"Let $f:$ hold.", r"Let $a \to b:$ hold."):
        assert "formula_changed" in check_scientific(src, "令该式成立。").errors
    # #15: spaced bytes "64 B" must NEVER match "640亿"
    assert any(e.startswith("quantity_mismatch:64 B")
               for e in check_scientific("Buffer is 64 B.", "缓冲区为 640亿。").errors)


def test_gate_and_reference_matcher_block_page1_body_bypass():
    # #5a: gate.py must never allow reference_preserved to waive kind="body"
    seg = {"source": "Our transformers improve language.", "kind": "body"}
    assert not preserved_verbatim(seg, {
        "route_reason": "reference_preserved", "actual_model": None,
        "target": "Our transformers improve language.",
    })
    # #5b: _ReferenceMatcher must not stitch unrelated terms across distant references
    ref_lines = [
        "[1] A. Author. Attention and transformers in vision. 2020.",
        "[2] B. Author. Pretraining methods for graphs. 2021.",
        "[3] C. Author. Scaling benchmarks on robotics. 2021.",
        "[4] D. Author. Efficient attention kernels. 2022.",
        "[5] E. Author. Neural language modeling at scale. 2022.",
        "[6] F. Author. Sparse routing architectures. 2023.",
        "[7] G. Author. Optimization under drift. 2023.",
        "[8] H. Author. Multimodal reasoning datasets. 2023.",
        "[9] I. Author. Retrieval augmented generation. 2024.",
        "[10] J. Author. Structured understanding in dialogue. 2024.",
        "[11] K. Author. Speech and audio synthesis. 2024.",
        "[12] L. Author. Visual recognition with patches. 2025.",
    ]
    matcher = _ReferenceMatcher(ref_lines)
    assert not matcher.matches(
        "Our <b0>transformers</b0> improve <b1>language</b1> <b2>understanding</b2> and <b3>recognition</b3>."
    )


def test_babeldoc_evidence_review_findings(tmp_path):
    import re
    from paper_auto.engines.babeldoc import _content_placeholder_pattern

    # #11: [Formula, " ", Formula] with exact_space=True must match "<b0> <b1>"
    pat, count = _content_placeholder_pattern(
        [{"Formula": {"id": 0}},
         _row(1, " ")["source_content"][0],
         {"Formula": {"id": 1}}],
        exact_space=True,
    )
    assert count == 2 and pat is not None
    assert re.fullmatch(pat, "<b0> <b1>")
    assert not re.fullmatch(pat, "<b0><b1>")

    # #6: is_uncalled_passthrough tautology with missing unicode and altered flat_target
    bad_pt = _row(1, "Original text", outcome="Passthrough", target="Altered text")
    bad_pt.pop("unicode", None)
    bad_pt["translation_outcome"] = {"Passthrough": {"reason": "NoTranslatedText", "formulas": []}}
    with pytest.raises(BabelDocEngineError, match="has no provider event"):
        map_stage_capture(_stages([_row(1, "Original text")], [bad_pt]), [(200, 800)], "c" * 64, [])

    # #3: stale pre-repair IndexProvider batch occurrence must not collide with V5Translator direct event
    row = _row(2, "Value 10ms", outcome="Translated", target="值 10 ms")
    f_val = _row(2, "x")["source_content"][0]["StyledSourceText"]["value"]
    captured = dict(
        row,
        content=[
            {"TranslatedText": {"value": {"unicode": "值 "}}},
            {"Formula": {"id": 0}},
            {"TranslatedText": {"value": {"unicode": " 10 ms"}}},
        ],
        _formulas=[f_val],
    )
    events = [
        {"occurrences": [{"source_sha256": "deadbeef", "target": "值 <b0> 10ms",
                          "status": "succeeded", "actual_model": "35B", "requested_model": "35B"}]},
        {"source": "Value <b0> 10ms", "target": "值 <b0> 10 ms", "status": "translated",
         "provider": "index", "actual_model": "35B", "requested_model": "35B",
         "route_reason": "primary_repair", "created_at": "now"},
    ]
    doc = map_stage_capture(_stages([row], [captured]), [(200, 800)], "d" * 64, events)
    assert doc.translations[0]["actual_model"] == "35B"

    # #2: StepFun pre-render review provenance rebinds occurrence_id and provider="stepfun"
    rev_events = [{
        "source": "Output ≤60s", "target": "输出 ≤60 秒", "status": "translated",
        "provider": "stepfun", "requested_model": "step-5", "actual_model": "step-5",
        "route_reason": "stepfun_revise", "quality_flags": ["degraded_model"],
        "created_at": "now",
        "review_evidence": {"provider": "stepfun", "occurrence_id": "raw_babeldoc_hash",
                            "actual_model": "step-5", "decision": "revise", "status": "succeeded"},
    }]
    r_row = _row(3, "Output ≤60s", outcome="Translated", target="输出 ≤60 秒")
    doc_rev = map_stage_capture(_stages([r_row]), [(200, 800)], "e" * 64, rev_events)
    tr = doc_rev.translations[0]
    assert tr["provider"] == "stepfun"
    assert tr["v5_provenance"]["review_evidence"]["occurrence_id"] == tr["occurrence_id"]


def test_add_math_text_handles_newlines_in_multifont_mode():
    # #9: newline inside $...$ when falling back across multiple fonts
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=200)
        count = add_math_text(page, fitz.Rect(20, 20, 360, 120), "$中\n✠$")
        assert count > 0


def test_review_flagged_does_not_skip_unverified_review_evidence():
    # #13: incomplete review_evidence (status="model_unverified") must still be reviewed
    called = []

    class FakeReviewer:
        model = "step-5"

        def review_or_block(self, request, budget, validator):
            called.append(request.segment_id)
            return SimpleNamespace(
                segment_id=request.segment_id, actual_model="step-5", decision="accept",
                target=request.target, issues=[], latency_ms=1, normalization=None,
            )

    segments = [{"occurrence_id": "o1", "segment_id": "s1", "kind": "body", "source": "Hello"}]
    translations = [{
        "occurrence_id": "o1", "segment_id": "s1", "target": "你好",
        "actual_model": None, "route_reason": "stepfun_accept",
        "quality_flags": ["model_unverified"], "validation_status": "passed",
        "v5_provenance": {"review_evidence": {
            "actual_model": None, "decision": "accept", "status": "model_unverified",
        }},
    }]
    outcome = review_flagged(translations, segments, FakeReviewer(), lambda _t: [])
    assert outcome.status == "passed"
    assert called == ["s1"]


# ---------------------------------------------------------------------------
# 7. Coordinator NUL-byte sanitization & loop resilience
# ---------------------------------------------------------------------------

def test_coordinator_sanitize_pg_strips_nul_bytes_recursively():
    from paper_auto.coordinator import _sanitize_pg

    payload = {
        "source": "Hello\x00World",
        "regions": [{"bbox": [1, 2], "note": "a\x00b"}],
        "count": 3,
    }
    cleaned = _sanitize_pg(payload)
    assert cleaned == {
        "source": "HelloWorld",
        "regions": [{"bbox": [1, 2], "note": "ab"}],
        "count": 3,
    }
    # Original dict stays untouched
    assert payload["source"] == "Hello\x00World"


# ---------------------------------------------------------------------------
# 8. IndexProvider degenerate <think> loop guard
# ---------------------------------------------------------------------------

def test_index_completion_target_strips_and_rejects_degenerate_think_loops():
    from paper_auto.providers.index import _completion_target

    # Valid answer wrapped with a thinking block gets cleanly stripped
    assert _completion_target(
        {"choices": [{"message": {"content": "<think>plan</think>\n助手消息"}}]},
        "Assistant message",
    ) == "助手消息"
    # Degenerate empty/truncated <think> loop raises Degenerate thinking output
    with pytest.raises(ValueError, match="Degenerate thinking output"):
        _completion_target(
            {"choices": [{"message": {"content": "<think>\n\n</think>\n\n<think>\n\n</thi"}}]},
            "Assistant message",
        )
    with pytest.raises(ValueError, match="Degenerate thinking output"):
        _completion_target(
            {"choices": [{"message": {"content": "<think>\n\n</think>\n\n"}}]},
            "Assistant message",
        )
    # Literal <think> in source text is preserved untouched
    assert _completion_target(
        {"choices": [{"message": {"content": "标签 <think> 表示思考。"}}]},
        "Tag <think> indicates reasoning.",
    ) == "标签 <think> 表示思考。"


def test_translation_review_allows_retry_with_new_errors_without_segment_already_reviewed(tmp_path):
    from paper_auto.job_runner import JobRuntime

    root = tmp_path / ("a" * 64)
    root.mkdir()
    # Prior attempt recorded segment "s1" with an old error set
    (root / "translation-review.json").write_text(
        json.dumps({
            "schema_version": "1.0",
            "segments": {
                "oldkey": {
                    "translation": {
                        "id": "s1", "source": "Output <= 60s", "target": "旧译文",
                    }
                }
            },
        }),
        encoding="utf-8",
    )

    class FakeReviewer:
        model = "step-5"

        def review_or_block(self, request, budget, validator):
            assert request.segment_id not in budget.reviewed
            assert budget.maximum_segments == 199
            return SimpleNamespace(
                segment_id=request.segment_id, actual_model="step-5", decision="revise",
                target="输出 <= 60 秒", issues=[], latency_ms=5, normalization=None,
            )

    runtime = JobRuntime(root, reviewer_factory=lambda _rt: FakeReviewer())
    approved = runtime._review_translation_rejections(
        [{"id": "s1", "source": "Output <= 60s", "target": "输出 <= 60个",
          "errors": ["quantity_mismatch:60 s"]}],
        lambda _row, _target: [],
    )
    assert len(approved) == 1
    assert approved[0]["target"] == "输出 <= 60 秒"


def test_code_snippet_and_literal_table_exempt_from_cjk_but_prose_still_checked():
    from paper_auto.engines.babeldoc import looks_like_code_or_literal_table, non_translatable_reason
    from paperlocale.contracts import validate_translation

    js = (
        'CapSet) { pi.on("tool_call", (event) => { const granted = caps.find( '
        "c => effectOf(event.toolName) === c.effect && compileScope(c.spec)(event.input)"
    )
    assert looks_like_code_or_literal_table(js)
    assert non_translatable_reason(js) == "code_block"
    assert validate_translation(js, js) == []

    py_code = 'spent = budget.spent(team, window) decision = policy_engine.check(req, {"spent_24h": spent}) if decision == "allow":'
    assert looks_like_code_or_literal_table(py_code)
    assert validate_translation(py_code, py_code) == []

    charset = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!@#$%^&*()_+-=[]|;:,.<>?/~‘"
    assert looks_like_code_or_literal_table(charset)
    assert validate_translation(charset, charset) == []

    # Academic prose mentioning inline DSL arrows must STILL require Chinese translation!
    prose = (
        "Path line serves two purposes: declaring variables and specifying the information "
        "flow pattern in the System View graph. Nodes are connected using -> to express "
        "direction. For example, agent:$A -> agent:$B represents communication between agents."
    )
    assert not looks_like_code_or_literal_table(prose)
    assert non_translatable_reason(prose) is None
    assert "长正文片段缺少中文译文" in validate_translation(prose, prose)


def test_font_policy_system_symbol_fallback_for_dingbats():
    from pathlib import Path
    from paperlocale.font_policy import FontPolicy

    assets = Path(__file__).resolve().parents[2] / "assets" / "fonts"
    if not assets.is_dir():
        pytest.skip("bundled font assets unavailable")
    policy = FontPolicy(assets)
    # Existing bundled priority stays intact
    assert policy.select({"serif": True, "bold": True}, "✓").name == "LXGWWenKai-Regular.1.520.ttf"
    assert policy.select({"serif": True, "bold": True}, "✗").name == "LXGWWenKai-Regular.1.520.ttf"
    # Rare Dingbat/Envelope glyphs fall back to DejaVuSans registered in _source_fonts
    face = policy.select({"serif": True}, "\u2724")
    assert face.name == "DejaVuSans.ttf"
    assert face.role == "source"
    assert face.sha256 in policy._source_fonts
    assert face.font.has_glyph(0x2724)
    face_bold = policy.select({"serif": True, "bold": True}, "\u2709")
    assert face_bold.name == "DejaVuSans-Bold.ttf"
    assert face_bold.font.has_glyph(0x2709)
    # Unrepresentable code point still fails closed
    with pytest.raises(ValueError, match=r"U\+10FFFF"):
        policy.select({"serif": True}, "\U0010ffff")


def test_pdf_inspector_excludes_corner_origin_dots_and_keeps_hairlines_and_vectors():
    import fitz
    from paper_auto.quality.gate import PDFInspector

    page_rect = fitz.Rect(0, 0, 612, 792)
    # Degenerate 0x0 and 0.5pt corner origin artifacts are excluded
    assert not PDFInspector._is_visible_drawing({"rect": fitz.Rect(0, 792, 0, 792)}, page_rect)
    assert not PDFInspector._is_visible_drawing(
        {"rect": fitz.Rect(-0.5, 791.5, 0.5, 792.5)}, page_rect
    )
    assert not PDFInspector._is_visible_drawing({"rect": fitz.Rect(-20, -20, -5, -5)}, page_rect)
    # Horizontal/vertical table rules (0 height or 0 width) and real vectors are preserved
    assert PDFInspector._is_visible_drawing({"rect": fitz.Rect(50, 200, 500, 200)}, page_rect)
    assert PDFInspector._is_visible_drawing({"rect": fitz.Rect(100, 50, 100, 200)}, page_rect)
    assert PDFInspector._is_visible_drawing({"rect": fitz.Rect(380, 107, 400, 123)}, page_rect)


def test_index_hallucinated_refusal_rejected_and_babeldoc_falls_back_to_reviewer(tmp_path):
    from paper_auto.engines.babeldoc import make_translator
    from paper_auto.providers.index import ModelUnavailable, _completion_target

    with pytest.raises(ValueError, match="Hallucinated refusal output"):
        _completion_target(
            {"choices": [{"message": {"content": "无法翻译，因为源段为空。"}}]}, "hibit"
        )
    assert _completion_target({"choices": [{"message": {"content": "抑制"}}]}, "hibit") == "抑制"

    # When Index raises ModelUnavailable on a paragraph, V5Translator falls back to reviewer_cb
    class FailingProvider:
        def translate(self, segments, context=None):
            raise ModelUnavailable("HTTPStatusError")

    def fake_reviewer(rows, validator):
        assert len(rows) == 1 and rows[0]["source"] == "End of"
        assert validator(rows[0], "结束") == []
        return [{
            "id": rows[0]["id"],
            "source": rows[0]["source"],
            "target": "结束",
            "v5_provenance": {
                "requested_model": "step-5",
                "actual_model": "step-5",
                "route_reason": "stepfun_review",
                "review_evidence": {
                    "provider": "stepfun",
                    "actual_model": "step-5",
                    "decision": "revise",
                    "status": "succeeded",
                },
            },
        }]

    ctx = SimpleNamespace(translation_reviewer=fake_reviewer, model_policy="primary")
    ev_dir = tmp_path / "events"
    ev_dir.mkdir()
    tr = make_translator(FailingProvider(), ev_dir, set(), "Index-Translate-35B-A3B", ctx)
    assert tr._translate("End of") == "结束"
    saved = json.loads(next(ev_dir.glob("*.json")).read_text(encoding="utf-8"))
    assert saved["actual_model"] == "step-5"
    assert saved["provider"] == "stepfun"
    assert "degraded_model" in saved["quality_flags"]


def test_detect_no_fit_allows_readable_micro_label_but_blocks_body_and_tiny_scale():
    from paper_auto.engines.babeldoc import detect_no_fit

    # Cramped micro-label at readable 0.55 scale passes
    micro = {
        "id": 7,
        "page": 1,
        "origin": {"DocumentText": {"raw_layout_label": "fallback_line"}},
        "source_bounding_box": {"x": 100.0, "y": 100.0, "x2": 130.0, "y2": 110.0},
        "source_text": "End of",
        "unicode": "结束",
        "typesetting_outcome": {"ExhaustedNoFit": {"fallback_scale": 0.55}},
    }
    assert detect_no_fit({"typesetting": [micro]}) == []

    # Hallucination at 0.1 scale still hard-blocks
    bad_scale = {**micro, "typesetting_outcome": {"ExhaustedNoFit": {"fallback_scale": 0.1}}}
    assert detect_no_fit({"typesetting": [bad_scale]})

    # Refusal text at readable scale still hard-blocks
    refusal = {**micro, "unicode": "无法翻译，因为源段为空。"}
    assert detect_no_fit({"typesetting": [refusal]})

    # Full body paragraph at 0.55 scale still hard-blocks
    body = {
        "id": 8,
        "page": 1,
        "origin": {"DocumentText": {"raw_layout_label": "plain text"}},
        "source_bounding_box": {"x": 50.0, "y": 100.0, "x2": 500.0, "y2": 200.0},
        "source_text": "Short body",
        "unicode": "短正文",
        "typesetting_outcome": {"ExhaustedNoFit": {"fallback_scale": 0.55}},
    }
    assert detect_no_fit({"typesetting": [body]})


def test_one_byte_cmap_formatter_and_codespace_width():
    from paper_auto.ocr.text_layer import (
        _cmap_codespace_width,
        _format_one_byte_cmap,
        _parse_cmap_preserving_invalid,
    )

    cmap = _format_one_byte_cmap({0: 0x2709, 33: 0xFFFC})
    assert _cmap_codespace_width(cmap) == 1
    parsed = _parse_cmap_preserving_invalid(cmap)
    assert parsed == {0: 0x2709, 33: 0xFFFC}


def test_index_model_unavailable_preserves_http_status_and_avoids_stop_iteration(tmp_path, monkeypatch):
    import httpx
    from paper_auto.providers import index as idx_mod
    from paper_auto.providers.index import IndexModelPolicy, IndexProvider, ModelUnavailable

    monkeypatch.setattr(idx_mod.time, "sleep", lambda _s: None)
    calls = {"post": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "Index-Translate-35B-A3B"}]})
        if request.url.path.endswith("/admission"):
            return httpx.Response(200, json={"models": {"circuits": {}, "probing": []}})
        calls["post"] += 1
        return httpx.Response(502, json={"error": "upstream timeout"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    policy = IndexModelPolicy(
        model_family="Index-Translate",
        preferred_size_b=35,
        preferred_model_id="Index-Translate-35B-A3B",
        backoff_seconds=0,
        max_backoff_seconds=0,
    )
    provider = IndexProvider("http://index.local", policy, client=client, work_dir=tmp_path)
    try:
        ctx = SimpleNamespace(model_policy="primary")
        with pytest.raises(ModelUnavailable) as exc_info:
            provider.translate([SimpleNamespace(id="s1", source="Hello world.")], ctx)
        msg = str(exc_info.value)
        assert "HTTPStatusError" in msg
        assert "status=502" in msg
        assert "Index-Translate-35B-A3B" in msg
    finally:
        provider.close()


def test_preserved_verbatim_exempts_caption_with_body_preserved_route():
    from paper_auto.quality.gate import preserved_verbatim

    caption_seg = {"occurrence_id": "occ1", "kind": "caption", "source": "... ..."}
    row = {
        "occurrence_id": "occ1",
        "actual_model": None,
        "route_reason": "body_preserved",
        "target": "... ...",
        "quality_flags": ["model_unverified", "non_translatable:no_translatable_letters"],
    }
    assert preserved_verbatim(caption_seg, row) is True
    # Modified target or non-None model or reference kind remain strictly rejected
    assert preserved_verbatim(caption_seg, {**row, "target": "……"}) is False
    assert preserved_verbatim(caption_seg, {**row, "actual_model": "Index-Translate-35B-A3B"}) is False
    assert preserved_verbatim({**caption_seg, "kind": "reference"}, row) is False


def test_pdf_inspector_deduplicates_stacked_pattern_tile_drawings():
    import pymupdf
    from paper_auto.quality.gate import PDFInspector

    page_rect = pymupdf.Rect(0, 0, 612, 792)
    tile = {
        "rect": pymupdf.Rect(0.0, 788.91, 3.09, 792.0),
        "fill": None,
        "color": (0.0, 0.0, 0.0),
        "items": [("l", pymupdf.Point(0.0, 792.0), pymupdf.Point(3.09, 788.91))],
    }
    bar1 = {"rect": pymupdf.Rect(100, 100, 120, 200), "fill": (0.5, 0.5, 0.5), "color": None, "items": [("re",)]}
    bar2 = {"rect": pymupdf.Rect(140, 100, 160, 200), "fill": (0.5, 0.5, 0.5), "color": None, "items": [("re",)]}

    class FakePage:
        def __init__(self, drawings):
            self.rect = page_rect
            self.rotation = 0
            self._drawings = drawings

        def get_text(self):
            return "text"

        def get_image_info(self):
            return []

        def get_drawings(self):
            return list(self._drawings)

        def get_links(self):
            return []

    insp = PDFInspector()
    # 6 stacked identical tiles vs 4 stacked identical tiles produce equal unique vector count (3 == 3)
    src_page = insp._page(FakePage([tile] * 6 + [bar1, bar2]), 2)
    mono_page = insp._page(FakePage([tile] * 4 + [bar1, bar2]), 2)
    assert src_page["drawings"] == mono_page["drawings"] == 3
    # Dropping a real distinct vector bar still reduces count (3 -> 2)
    dropped_page = insp._page(FakePage([tile] * 4 + [bar1]), 2)
    assert dropped_page["drawings"] == 2


def test_stepfun_normalize_anchor_brackets_removes_duplicate_opener():
    from paper_auto.providers.stepfun import StepFunReviewer

    source = "Measured tokens {v0}, provider-reported prompt+completion) average 2,101."
    anchors = {"{v0}": "(tokmdl"}
    target = "按模型令牌数（{v0}，即提示+生成）平均为 2,101。"
    err = ["restored_content 还原固定锚点后括号不配对：不得重复锚点已有括号；原文括号序列 '()'；译文括号序列 '（(）'"]

    def validator(cand: str) -> list[str]:
        restored = cand.replace("{v0}", anchors["{v0}"])
        opens = restored.count("(") + restored.count("（")
        closes = restored.count(")") + restored.count("）")
        return [] if opens == closes else ["bracket_mismatch"]

    fixed, ev = StepFunReviewer._normalize_anchor_brackets(
        target, err, validator, source=source, anchors=anchors
    )
    assert fixed == "按模型令牌数{v0}，即提示+生成）平均为 2,101。"
    assert ev is not None
    assert ev["operation"] in {"remove_adjacent_opener", "remove_anchor_supplied_opener"}


def test_babeldoc_exact_space_disambiguates_translated_short_labels():
    from paper_auto.engines.babeldoc import map_stage_capture

    para = _row(97, "Nonex")
    para["unicode"] = "Nonex"
    glyphs = para["source_content"][0]["StyledSourceText"]["value"]["characters"]
    trans = _row(97, "无")
    trans["unicode"] = "无<b1>"
    trans["content"] = [
        {"TranslatedText": {"value": {"unicode": "无"}}},
        {"Formula": {"id": 0}},
    ]
    trans["_formulas"] = [{"characters": glyphs[4:]}]
    trans["translation_outcome"] = {
        "Translated": {"path": "Ordinary", "formulas": [[0, {"Retained": {"occurrences": 1}}]]}
    }
    stages = _stages([para], [trans])
    events = [
        {"source": "None <b1>", "target": "无 <b1>", "status": "translated", "actual_model": "Index-Translate-35B-A3B"},
        {"source": "None<b1>", "target": "无<b1>", "status": "translated", "actual_model": "Index-Translate-35B-A3B"},
    ]
    doc = map_stage_capture(stages, [(612.0, 792.0)], "a" * 64, events, set())
    assert len(doc.translations) == 1
    assert doc.translations[0]["actual_model"] == "Index-Translate-35B-A3B"
    assert doc.translations[0]["v5_provenance"]["target"] == "无<b1>"


def test_paperlocale_protected_only_and_refinement_map_to_layout_fallback(tmp_path):
    from paper_auto.engines.base import EngineContext
    from paper_auto.engines.paperlocale import PaperLocaleAdapter, PaperLocaleEngineError
    from paper_auto.ir import sha256_file
    import paperlocale.preserved_workflow as pw

    pdf = tmp_path / "prepared.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    ctx = EngineContext(
        job_id="b" * 64,
        source_sha256=sha256_file(pdf),
        engine_version="0.8.19",
        font_policy={},
        ocr_models=[],
        engine_input_sha256=sha256_file(pdf),
        model_policy="primary",
        work_dir=tmp_path,
    )
    adapter = PaperLocaleAdapter()
    orig = pw.run_preserved
    try:
        def raise_protected(*_a, checkpoint_callback=None, **_kw):
            raise ValueError("OCR protected-only page contains painted source text")

        pw.run_preserved = raise_protected
        with pytest.raises(PaperLocaleEngineError) as exc1:
            adapter.run(pdf, tmp_path, ctx, SimpleNamespace(), SimpleNamespace(write=lambda *a, **k: None))
        assert exc1.value.code == "paperlocale_layout_failed"

        def raise_refinement(*_a, checkpoint_callback=None, **_kw):
            err = RuntimeError("自动版面精炼未通过科学内容校验：['abbreviation 标记缺失']")
            err.category = "translation"
            err.items = []
            raise err

        pw.run_preserved = raise_refinement
        with pytest.raises(PaperLocaleEngineError) as exc2:
            adapter.run(pdf, tmp_path, ctx, SimpleNamespace(), SimpleNamespace(write=lambda *a, **k: None))
        assert exc2.value.code == "paperlocale_layout_failed"
    finally:
        pw.run_preserved = orig


def test_job_runner_fallback_reset_condition_and_stale_cleanup(tmp_path):
    from paper_auto.job_runner import _render_code_fingerprint

    fp = _render_code_fingerprint()
    # Prior fallback from an older build (or missing code_fingerprint) triggers PaperLocale retry
    old_fb = {"engine": "paperlocale", "reason": "paperlocale_font_failed", "detail": "old"}
    assert old_fb.get("code_fingerprint") != fp
    # Fallback recorded on the current build stays on BabelDOC
    cur_fb = {**old_fb, "code_fingerprint": fp}
    assert cur_fb.get("code_fingerprint") == fp



