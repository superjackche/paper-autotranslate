"""Unit tests for translation speed optimizations, appendix preservation, and 3-layer review."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pymupdf as fitz

from index_transport.stream_completion import _has_degenerate_repetition
from paper_auto.engines.babeldoc import _babeldoc_pages_spec, reference_region
from paper_auto.ocr.gateway import OCRGateway
from paper_auto.ocr.text_layer import build_prepared_pdf
from paper_auto.providers.index import (
    IndexModelPolicy,
    IndexProvider,
    ReviewBudget,
    ReviewResponse,
    _translation_prompt,
)
from paper_auto.providers.lifecycle import review_flagged
from paper_auto.providers.review_policy import (
    run_semantic_review_batches,
    score_segment_risk,
    select_semantic_review_items,
    semantic_review_mode,
)


def _make_pdf(path: Path, pages: list[list[tuple[tuple[float, float], str, str, float]]]) -> Path:
    doc = fitz.open()
    for items in pages:
        page = doc.new_page(width=600, height=800)
        for pos, text, fontname, fontsize in items:
            page.insert_text(pos, text, fontname=fontname, fontsize=fontsize)
    doc.save(path)
    doc.close()
    return path


def test_babeldoc_reference_region_preserves_appendix_after_references(tmp_path):
    pdf_path = _make_pdf(
        tmp_path / "with_appendix.pdf",
        [
            [((72, 100), "1 Introduction", "hebo", 14), ((72, 130), "Main body text.", "helv", 11)],
            [((72, 100), "2 Method", "hebo", 14), ((72, 130), "More body text.", "helv", 11)],
            [
                ((72, 100), "Conclusion text here.", "helv", 11),
                ((72, 200), "References", "hebo", 14),
                ((72, 230), "[1] A. Smith, B. Jones. Deep Learning (2020).", "helv", 10),
            ],
            [
                ((72, 100), "[2] C. Lee, D. Kim. Fast Translation (2021).", "helv", 10),
                ((72, 130), "[3] E. Wang. Another Paper (2022).", "helv", 10),
            ],
            [
                ((72, 100), "A. MELON Implementation Details", "hebo", 14),
                ((72, 130), "This appendix describes all hyperparameters.", "helv", 11),
            ],
            [
                ((72, 100), "Additional ablation results in appendix.", "helv", 11),
            ],
        ],
    )
    region = reference_region(pdf_path)
    assert region.end_boundary is not None
    assert region.end_boundary[0] == 5
    # Pure reference page 4 is skipped; pages 1-3 and appendix pages 5-6 are translated!
    assert _babeldoc_pages_spec(6, region) == "1-3,5-6"
    assert all(e.page in {3, 4} for e in region.entries)
    assert not any("MELON" in e.text for e in region.entries)


def test_babeldoc_reference_region_does_not_split_on_author_line(tmp_path):
    pdf_path = _make_pdf(
        tmp_path / "no_appendix.pdf",
        [
            [((72, 100), "1 Introduction", "hebo", 14)],
            [
                ((72, 100), "References", "hebo", 14),
                ((72, 130), "A. Smith, B. Jones (2020). Neural Nets.", "helv", 10),
                ((72, 150), "B. Brown, C. Davis (2021). Transformers.", "helv", 10),
            ],
            [
                ((72, 100), "C. White (2022). Final Reference.", "helv", 10),
            ],
        ],
    )
    region = reference_region(pdf_path)
    assert region.end_boundary is None
    assert _babeldoc_pages_spec(3, region) == "1-2"


def test_local_cmap_repair_skips_cloud_ocr_for_native_page(tmp_path):
    source = tmp_path / "native-broken-cmap.pdf"
    doc = fitz.open()
    page = doc.new_page(width=400, height=500)
    page.insert_text(
        (40, 60),
        "This is a completely native academic paper page with plenty of readable English prose "
        "and only one broken Type1 math glyph that local CMap repair can fix deterministically.",
        fontname="helv",
        fontsize=11,
    )
    font_xref = page.get_fonts()[0][0]
    descriptor = doc.get_new_xref()
    doc.update_object(descriptor, "<< /Type /FontDescriptor /CharSet (/parenleftbig) >>")
    doc.xref_set_key(font_xref, "FontDescriptor", f"{descriptor} 0 R")
    encoding = doc.get_new_xref()
    doc.update_object(encoding, "<< /Type /Encoding /Differences [1 /parenleftbig] >>")
    doc.xref_set_key(font_xref, "Encoding", f"{encoding} 0 R")
    stream = doc.xref_stream(page.get_contents()[0])
    doc.update_stream(
        page.get_contents()[0],
        stream + b"\nq BT /helv 11 Tf 1 0 0 1 40 300 Tm [<01>] TJ ET Q\n",
    )
    doc.save(source)
    doc.close()

    called = {"ocr": 0}
    gateway = OCRGateway("http://gateway", "token")

    def fail_if_called(*args, **kwargs):
        called["ocr"] += 1
        raise AssertionError("Cloud OCR must not be called when local CMap repair resolves all review pages")

    gateway.run = fail_if_called
    prepared, receipt = build_prepared_pdf(source, tmp_path / "work", gateway)
    assert called["ocr"] == 0
    assert receipt["evidence"] == "local_cmap_repaired"
    assert receipt["provider_job_ids"] == []
    assert receipt["cmap_repairs"]
    with fitz.open(prepared) as repaired:
        extracted = repaired[0].get_text()
        assert "\ufffd" not in extracted and "\x00" not in extracted
        assert "(" in extracted


def test_index_provider_default_admission_matches_workers_and_qps(monkeypatch):
    monkeypatch.setenv("PAPER_AUTO_INDEX_QPS", "15")
    monkeypatch.setenv("PAPER_AUTO_INDEX_CLIENT_BACKOFF", "2")

    class FakeClient:
        def get(self, url, **kwargs):
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"data": [{"id": "Index-Translate-35B-A3B"}]},
                headers={},
            )

    policy = IndexModelPolicy(model_family="Index-Translate", preferred_size_b=35)
    provider = IndexProvider("http://bridge", policy, client=FakeClient(), max_workers=16)
    try:
        assert provider.admission.maximum == 16
        assert abs(1.0 / provider.admission.interval - 15.0) < 0.01
        assert provider.admission.backoff == 2.0
    finally:
        provider.close()


def test_stream_completion_detects_degenerate_repetition():
    assert not _has_degenerate_repetition("Normal scientific translation without loops. " * 4)
    assert _has_degenerate_repetition("前缀正常文本" + ("重复片段" * 80))
    assert _has_degenerate_repetition("A" * 300)


def test_three_layer_review_policy_scoring_and_concurrency():
    assert semantic_review_mode("") == "risk"
    assert semantic_review_mode("off") == "off"
    assert semantic_review_mode("all") == "all"
    assert semantic_review_mode("1") == "all"

    high_score, reasons = score_segment_risk(
        "Unlike baseline methods, our approach significantly outperforms prior detectors.",
        "与基线方法不同，我们的方法显著优于先前的检测器。",
    )
    assert high_score >= 3
    assert "polarity_or_comparison" in reasons

    low_score, _ = score_segment_risk(
        "Figure 2 illustrates the overall architecture of the system in detail.",
        "图2详细展示了系统的整体架构。",
    )
    assert low_score == 0

    items = [
        {"id": "1", "source": "Figure 2 illustrates the overall architecture of the system in detail.", "target": "图2详细展示了系统的整体架构。"},
        {"id": "2", "source": "Our method outperforms the baseline and never degrades accuracy.", "target": "我们的方法不如基线。"},
    ]
    selected = select_semantic_review_items(items, mode="risk")
    assert [it["id"] for it in selected] == ["2"]

    class SlowBatchReviewer:
        def __init__(self):
            self.active = 0
            self.peak = 0
            self.lock = threading.Lock()

        def review_semantic_batch(self, batch):
            with self.lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
            time.sleep(0.05)
            with self.lock:
                self.active -= 1
            return {batch[0]["id"]: batch[0]["target"] + "（已校）"}

    big_items = [
        {
            "id": str(i),
            "source": f"Unlike baseline {i}, our method outperforms prior work significantly.",
            "target": f"译文{i}",
        }
        for i in range(30)
    ]
    reviewer = SlowBatchReviewer()
    patched = run_semantic_review_batches(reviewer, big_items, mode="risk", batch_size=15, max_workers=4)
    assert reviewer.peak >= 2
    assert len(patched) == 2


def test_review_flagged_runs_concurrently_and_preserves_order():
    class ConcurrentReviewer:
        model = "step-5"

        def __init__(self):
            self.active = 0
            self.peak = 0
            self.lock = threading.Lock()

        def review_or_block(self, request, budget, validator=None):
            with self.lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
            time.sleep(0.04)
            with self.lock:
                self.active -= 1
            return ReviewResponse(
                segment_id=request.segment_id,
                decision="revise",
                target=request.target + "-fixed",
                issues=[],
                actual_model="step-5",
                latency_ms=40,
            )

    segments = [
        {"occurrence_id": f"o{i}", "segment_id": f"s{i}", "kind": "body", "source": f"Source text {i}."}
        for i in range(4)
    ]
    translations = [
        {"occurrence_id": f"o{i}", "segment_id": f"s{i}", "target": f"译文{i}", "quality_flags": ["review_required"]}
        for i in range(4)
    ]
    reviewer = ConcurrentReviewer()
    outcome = review_flagged(translations, segments, reviewer, lambda t: [], budget=ReviewBudget(10, 10000))
    assert outcome.status == "passed"
    assert reviewer.peak >= 2
    assert [r["occurrence_id"] for r in outcome.translations] == ["o0", "o1", "o2", "o3"]
    assert [r["target"] for r in outcome.translations] == ["译文0-fixed", "译文1-fixed", "译文2-fixed", "译文3-fixed"]


def test_translation_prompt_injects_only_matching_paper_glossary_terms():
    seg = SimpleNamespace(id="s1", source="MELON improves robustness against indirect prompt injection.")
    ctx = SimpleNamespace(
        source_language="en",
        target_language="zh-CN",
        paper_glossary={
            "MELON": "MELON",
            "prompt injection": "提示词注入",
            "UnrelatedTerm": "无关术语",
        },
    )
    prompt = _translation_prompt(seg, ctx)
    assert "Preferred paper terminology" in prompt
    assert "\"MELON\": \"MELON\"" in prompt
    assert "\"prompt injection\": \"提示词注入\"" in prompt
    assert "UnrelatedTerm" not in prompt
