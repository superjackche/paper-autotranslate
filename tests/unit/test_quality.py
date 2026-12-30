from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from paper_auto.quality.gate import evaluate
from paper_auto.quality.scientific import check_scientific


class Inspector:
    def __init__(self, width=300, height=400, pages=1, images=0, drawings=0):
        self.width, self.height, self.count = width, height, pages
        self.images, self.drawings = images, drawings

    def inspect(self, path):
        return {"fonts": ["EmbeddedSerif"], "pages": [
            {"page": number, "width": self.width, "height": self.height, "rotation": 0,
             "text": "Translated content", "images": self.images, "drawings": self.drawings,
             "links": []} for number in range(1, self.count + 1)]}


@pytest.fixture
def passing_job(tmp_path):
    from unit.conftest import build_pdf, canonical_rows, manifest_for, write_ir
    root = tmp_path / "job"
    root.mkdir()
    (root / "outputs").mkdir()
    build_pdf(root / "source.pdf")
    build_pdf(root / "outputs/zh.pdf")
    manifest = manifest_for(root)
    manifest["artifacts"].append({"path": "outputs/zh.pdf",
                                  "sha256": hashlib.sha256((root / "outputs/zh.pdf").read_bytes()).hexdigest(),
                                  "bytes": (root / "outputs/zh.pdf").stat().st_size})
    segments, translations = canonical_rows()
    write_ir(root, segments, translations)
    (root / "qa-report.json").write_text(json.dumps({"errors": [], "visual_inspection_required": False}))
    outputs = {"mono": {"path": "outputs/zh.pdf", "sha256": manifest["artifacts"][-1]["sha256"]}}
    return SimpleNamespace(root=root, manifest=manifest, outputs=outputs, segments=segments,
                           translations=translations, inspector=Inspector())


def test_scientific_checks_literal_formulas_without_protected_objects():
    source = r"Solve \[p = \frac{-5240}{524}\] for p."
    good = check_scientific(source, r"求解 \[p = \frac{-5240}{524}\] 中的 p。")
    assert good.formulas == 1
    assert good.errors == []
    bad = check_scientific(source, "求解 p 的值。")
    assert "formula_changed" in bad.errors


def test_scientific_units_placeholders_and_urls():
    good = check_scientific("At 12 MeV with {v1} see https://example.org/a", "在 12 MeV 下 {v1} 见 https://example.org/a")
    assert good.expected == good.matched == 1
    assert good.errors == []
    bad = check_scientific("At 12 MeV", "在 12 GeV 下")
    assert any(error.startswith("quantity_mismatch") for error in bad.errors)
    assert check_scientific("Use {v1}", "使用 {v2}").errors


def test_passing_report_has_fixed_schema(passing_job):
    report = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs,
                      inspector=passing_job.inspector)
    assert report.status == "passed", report["blocking_errors"]
    assert set(report) == {"schema_version", "status", "blocking_errors", "warnings", "coverage",
                           "protected", "quantities", "pages", "models", "ocr", "engine",
                           "source_sha256", "output_sha256", "generated_at"}
    assert report["coverage"]["eligible"] == report["coverage"]["translated"] == 1


def test_missing_translation_blocks(passing_job):
    from unit.conftest import write_ir
    write_ir(passing_job.root, passing_job.segments, [])
    report = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs,
                      inspector=passing_job.inspector)
    assert report.status == "blocked"
    assert any(error.startswith("translation_missing:") for error in report["blocking_errors"])


def test_model_unverified_and_degraded_are_explicit(passing_job):
    from unit.conftest import write_ir
    passing_job.translations[0]["actual_model"] = None
    passing_job.translations[0]["quality_flags"] = ["model_unverified"]
    write_ir(passing_job.root, passing_job.segments, passing_job.translations)
    report = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs,
                      inspector=passing_job.inspector)
    assert report.status == "blocked"
    assert "degraded_model" not in report["warnings"]


def test_reviewed_model_evidence_can_resolve_unverified_translation(passing_job):
    from unit.conftest import write_ir
    passing_job.translations[0]["actual_model"] = None
    passing_job.translations[0]["quality_flags"] = ["model_unverified"]
    passing_job.translations[0]["v5_provenance"] = {"review_evidence": {
        "actual_model": "step-5", "decision": "accept", "status": "succeeded",
        "occurrence_id": passing_job.translations[0]["occurrence_id"],
    }}
    write_ir(passing_job.root, passing_job.segments, passing_job.translations)
    report = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs,
                      inspector=passing_job.inspector)
    assert report.status == "passed"
    passing_job.translations[0]["v5_provenance"]["review_evidence"]["status"] = "model_unverified"
    write_ir(passing_job.root, passing_job.segments, passing_job.translations)
    report = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs,
                      inspector=passing_job.inspector)
    assert report.status == "blocked"


def test_manual_review_does_not_become_passed(passing_job):
    (passing_job.root / "qa-report.json").write_text(json.dumps({
        "errors": [], "visual_inspection_required": True}))
    report = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs,
                      inspector=passing_job.inspector)
    assert report.status == "manual_review"
    assert "visual_inspection_required" in report["warnings"]


def test_dual_geometry_and_links_block(passing_job):
    from unit.conftest import build_pdf
    build_pdf(passing_job.root / "outputs/bilingual.pdf", width=600)
    passing_job.outputs["dual"] = "outputs/bilingual.pdf"
    dual = Inspector(width=600)
    class DualInspector:
        def inspect(self, path):
            return dual.inspect(path) if path.name == "bilingual.pdf" else passing_job.inspector.inspect(path)
    passed = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs, inspector=DualInspector())
    assert passed.status == "passed"
    dual.width = 601
    blocked = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs, inspector=DualInspector())
    assert "dual_geometry_mismatch" in blocked["blocking_errors"]


def test_missing_images_and_bad_upstream_qa_block(passing_job):
    class MissingImages(Inspector):
        def inspect(self, path):
            value = super().inspect(path)
            if path.name == "zh.pdf":
                for page in value["pages"]:
                    page["images"] = -1
            return value

    (passing_job.root / "qa-report.json").write_text(json.dumps({"errors": ["missing figure"]}))
    report = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs,
                      inspector=MissingImages())
    assert report.status == "blocked"
    assert "paperlocale_error:missing figure" in report["blocking_errors"]
    assert any(error.startswith("images_missing:") for error in report["blocking_errors"])


def test_output_hash_mismatch_blocks(passing_job):
    passing_job.outputs["mono"]["sha256"] = "0" * 64
    report = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs,
                      inspector=passing_job.inspector)
    assert "output_sha_mismatch:mono" in report["blocking_errors"]


def test_preserved_verbatim_segment_needs_no_model_evidence(passing_job):
    from unit.conftest import canonical_rows, write_ir
    segments, translations = canonical_rows(source="68.1", target="68.1")
    translations[0]["route_reason"] = "body_preserved"
    translations[0]["actual_model"] = None
    translations[0]["requested_model"] = "not_applicable"
    translations[0]["quality_flags"] = ["model_unverified"]
    translations[0]["validation_status"] = "manual_review"
    write_ir(passing_job.root, segments, translations)
    report = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs,
                      inspector=passing_job.inspector)
    assert report.status == "passed", report["blocking_errors"]


def test_preserved_route_that_changed_the_text_is_still_blocked(passing_job):
    from unit.conftest import canonical_rows, write_ir
    segments, translations = canonical_rows(source="68.1", target="68.2")
    translations[0]["route_reason"] = "body_preserved"
    translations[0]["actual_model"] = None
    translations[0]["quality_flags"] = ["model_unverified"]
    translations[0]["validation_status"] = "manual_review"
    write_ir(passing_job.root, segments, translations)
    report = evaluate(passing_job.root, passing_job.manifest, passing_job.outputs,
                      inspector=passing_job.inspector)
    assert report.status == "blocked"
    assert any(error.startswith("model_unverified:") for error in report["blocking_errors"])
    assert any(error.startswith("translation_not_passed:") for error in report["blocking_errors"])


def test_translated_punctuation_does_not_hide_a_url_or_doi():
    source = "Code at https://github.com/a/b and doi:10.1016/j.future.2025.107994."
    target = "代码见 https://github.com/a/b，doi：10.1016/j.future.2025.107994。"
    assert check_scientific(source, target).errors == []


def test_dropped_or_rewritten_url_and_doi_are_still_reported():
    assert any(error.startswith("url_missing") for error in check_scientific(
        "See https://reverie.herokuapp.com/UIST_Demo/",
        "见 https://reverie.herokuapp.com/UISTDemo/").errors)
    assert any(error.startswith("url_missing") for error in check_scientific(
        "See https://example.org/a", "见 https://example.org/a/b").errors)
    assert any(error.startswith("url_missing") for error in check_scientific(
        "See https://example.org/a", "见这里").errors)
    assert any(error.startswith("doi_missing") for error in check_scientific(
        "doi:10.1007/978-3-319-11599-3_5", "DOI：10.1007/978-3-319-11599-3。").errors)


def test_urls_glued_together_are_still_reported():
    source = "4https://github.com/USC-GVL/Agent-Driver 5https://allenai.org/data/strategyqa"
    target = "https://github.com/USC-GVL/Agent-Driverhttps://allenai.org/data/strategyqa"
    assert any(error.startswith("url_missing") for error in check_scientific(source, target).errors)
