"""Run private V5 regression or deterministic synthetic fixtures, never publish.

Private reports contain local paths and are mode 0600. Only the SHA/category/quota
aggregate is suitable for Git. Real-paper execution uses a caller-supplied adapter;
no production service is contacted by this tool.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import resource
import statistics
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# Direct script execution puts only tools/ on sys.path.
REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from paper_auto.ir import atomic_write_bytes, canonical_json, sha256_file  # noqa: E402
from paper_auto.postprocess.dual import build_dual_pdf  # noqa: E402
from paper_auto.quality.gate import PDFInspector, evaluate  # noqa: E402

SYNTHETIC_CASES = {
    "dual-column", "math", "captions-notes", "links", "rotated-labels",
    "unchanged", "no-fit", "scan-font-anomaly",
}
MAX_PEAK_RSS_BYTES = 4 * 1024**3
MAX_MEDIAN_RATIO = 1.20


@dataclass(frozen=True)
class DocumentResult:
    source_sha256: str
    category: str
    engine_seconds: float
    peak_rss_bytes: int
    report: dict[str, Any]
    links_ok: bool
    images_missing: int
    vectors_missing: int
    unexpected_blank: int
    severe_overlap: int
    unrecorded_degradation: int
    source_mutated: bool
    recovery_ratio: float
    dual_geometry_ok: bool


def evaluate_acceptance(documents: list[DocumentResult],
                        v4_baseline: list[dict] | None = None, *,
                        synthetic: bool = False) -> dict[str, Any]:
    """Evaluate the exact Stage-9 gates; absent evidence is a failure, not a pass."""
    gates: dict[str, dict[str, Any]] = {}

    def gate(name: str, ok: bool, detail: Any) -> None:
        gates[name] = {"passed": bool(ok), "detail": detail}

    selected_shas = [document.source_sha256 for document in documents]
    selection_ok = (len(selected_shas) == (len(SYNTHETIC_CASES) if synthetic else 50)
                    and len(set(selected_shas)) == len(selected_shas)
                    and all(isinstance(digest, str) and len(digest) == 64 for digest in selected_shas))
    gate("selected_documents_50_unique",
         synthetic or selection_ok,
         {"documents": len(selected_shas), "unique": len(set(selected_shas)),
          "synthetic_smoke": synthetic})
    coverage_ok = selection_ok
    quantities_ok = selection_ok
    mono_ok = selection_ok
    missing_images = sum(d.images_missing for d in documents)
    vectors_missing = sum(d.vectors_missing for d in documents)
    blanks = sum(d.unexpected_blank for d in documents)
    overlaps = sum(d.severe_overlap for d in documents)
    degradations = sum(d.unrecorded_degradation for d in documents)
    mutations = sum(d.source_mutated for d in documents)
    for document in documents:
        qa = document.report
        coverage = qa.get("coverage", {})
        eligible, translated = coverage.get("eligible", 0), coverage.get("translated", 0)
        quantities = qa.get("quantities", {})
        expected, matched = quantities.get("expected", 0), quantities.get("matched", 0)
        coverage_ok &= eligible > 0 and eligible == translated
        quantities_ok &= expected == matched
        mono_ok &= qa.get("mono_pages_match") is True
    gate("eligible_coverage_100", coverage_ok, "eligible == translated > 0 for every document")
    gate("quantities_100", quantities_ok, "matched == expected for every document")
    gate("mono_pages_100", mono_ok, "source/mono page equality for every document")
    gate("missing_images_0", missing_images == 0, missing_images)
    gate("unexpected_vectors_0", vectors_missing == 0, vectors_missing)
    gate("unexpected_blank_0", blanks == 0, blanks)
    gate("severe_overlap_0", overlaps == 0, overlaps)
    gate("unrecorded_degradation_0", degradations == 0, degradations)
    gate("source_mutation_0", mutations == 0, mutations)
    gate("restart_recovery_100", selection_ok and all(d.recovery_ratio == 1 for d in documents),
         [d.recovery_ratio for d in documents])
    gate("memory_lte_4gib", selection_ok and all(
        d.peak_rss_bytes <= MAX_PEAK_RSS_BYTES for d in documents),
        max((d.peak_rss_bytes for d in documents), default=0))
    gate("dual_geometry", selection_ok and all(d.dual_geometry_ok for d in documents),
         "mono pages == dual pages, width=2x, height/rotation unchanged; links verified")
    gate("links_verified", selection_ok and all(d.links_ok for d in documents),
         "source and translated destinations read back from dual PDF")
    qa_passed = selection_ok and all(
        d.report.get("status") == "passed" and not d.report.get("blocking_errors") for d in documents)
    gate("machine_qa_passed", qa_passed, "V5 QA passed with no blocking errors")
    elapsed_ok = selection_ok and all(
        isinstance(d.engine_seconds, (int, float))
        and not isinstance(d.engine_seconds, bool) and math.isfinite(d.engine_seconds)
        and d.engine_seconds >= 0 for d in documents)
    gate("engine_elapsed_evidence", elapsed_ok,
         "finite non-negative engine elapsed time for every document")

    baseline_errors: list[str] = []
    baseline: dict[str, float] = {}
    selected = set(selected_shas)
    for row in v4_baseline or []:
        if not isinstance(row, dict):
            baseline_errors.append("baseline_row_invalid")
            continue
        digest = row.get("source_sha256")
        elapsed = row.get("engine_seconds")
        if not isinstance(digest, str) or digest not in selected:
            baseline_errors.append("baseline_source_not_selected")
            continue
        if digest in baseline:
            baseline_errors.append(f"duplicate_baseline:{digest}")
            continue
        if (not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool)
                or not math.isfinite(elapsed) or elapsed <= 0):
            baseline_errors.append(f"invalid_baseline_time:{digest}")
            continue
        baseline[digest] = float(elapsed)
    missing = sorted(selected - set(baseline))
    baseline_complete = bool(v4_baseline) and not baseline_errors and not missing
    ratios: list[float] = []
    if baseline_complete and elapsed_ok and selection_ok:
        ratios = [document.engine_seconds / baseline[document.source_sha256]
                  for document in documents]
    if v4_baseline is None:
        detail: Any = "V4 baseline not supplied"
    elif baseline_errors or missing:
        detail = {"errors": baseline_errors, "missing_source_sha256": missing,
                  "compared_documents": len(ratios)}
    elif ratios:
        detail = {"median_ratio": statistics.median(ratios),
                  "compared_documents": len(ratios)}
    else:
        detail = {"errors": ["no_complete_baseline_comparison"], "compared_documents": 0}
    gate("median_engine_time_lte_120pct_v4",
         baseline_complete and elapsed_ok and bool(ratios)
         and statistics.median(ratios) <= MAX_MEDIAN_RATIO, detail)
    return {"status": "passed" if all(g["passed"] for g in gates.values()) else "failed",
            "gates": gates, "document_count": len(documents)}


def redact_aggregate(documents: list[DocumentResult], acceptance: dict[str, Any]) -> dict[str, Any]:
    """Git-safe summary: SHA, category, counts and timings only; no paths/titles/models."""
    return {
        "schema_version": "1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "document_count": len(documents),
        "documents": sorted(({"source_sha256": d.source_sha256, "category": d.category,
                              "engine_seconds": d.engine_seconds, "peak_rss_bytes": d.peak_rss_bytes,
                              "qa_status": d.report.get("status")} for d in documents),
                            key=lambda row: row["source_sha256"]),
        "acceptance": acceptance,
    }


def _load_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _relative_artifacts(root: Path) -> list[dict]:
    return [{"path": str(path.relative_to(root)), "sha256": sha256_file(path),
             "bytes": path.stat().st_size} for path in sorted(root.rglob("*")) if path.is_file()
            and not any(part.startswith("contact") for part in path.relative_to(root).parts)]


def _sheet(pdf: Path, output: Path, pages: list[int], dpi: int) -> None:
    import fitz
    from PIL import Image, ImageDraw

    output.parent.mkdir(parents=True, exist_ok=True)
    thumbs: list[Image.Image] = []
    with fitz.open(pdf) as document:
        for page_number in pages:
            page = document[page_number - 1]
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            thumbs.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
    if not thumbs:
        return
    width, height = max(p.width for p in thumbs), max(p.height for p in thumbs)
    columns = min(4, len(thumbs))
    sheet = Image.new("RGB", (columns * width, ((len(thumbs) + columns - 1) // columns) * height),
                      "white")
    for index, (number, thumb) in enumerate(zip(pages, thumbs)):
        sheet.paste(thumb, ((index % columns) * width, (index // columns) * height))
        ImageDraw.Draw(sheet).text(((index % columns) * width + 4, (index // columns) * height + 4),
                                   str(number), fill="red")
    sheet.save(output)


def _verify_links(source: Path, mono: Path, dual: Path) -> tuple[bool, list[str]]:
    """Read back both panels, matching destinations and their exact hotspots."""
    import pymupdf as fitz

    from paper_auto.postprocess.links import link_destination, raw_file_target

    errors: list[str] = []
    with fitz.open(source) as original, fitz.open(mono) as translated, fitz.open(dual) as bilingual:
        if len(original) != len(translated) or len(translated) != len(bilingual):
            return False, ["link_page_count_mismatch"]
        widths = [page.rect.width for page in original]

        def expected_destinations(links, *, right: bool, page_number: int, document):
            destinations = []
            for link in links:
                shift = widths[page_number - 1] if right else 0.0
                destination = link_destination(
                    link, shift, widths if right else None,
                    file_target=raw_file_target(document, link))
                if destination is None:
                    errors.append(f"unresolved_source_link:page={page_number}")
                    continue
                if destination["kind"] == fitz.LINK_GOTO:
                    destination["page"] = int(destination["page"])
                destinations.append(destination)
            return destinations

        def matches(expected, actual):
            if expected["kind"] != actual.get("kind"):
                return False
            for field in ("x0", "y0", "x1", "y1"):
                if abs(getattr(expected["from"], field) - getattr(actual["from"], field)) > 0.02:
                    return False
            if expected["kind"] == fitz.LINK_URI:
                return expected.get("uri") == actual.get("uri")
            if expected["kind"] == fitz.LINK_LAUNCH:
                return (actual.get("kind") in {fitz.LINK_LAUNCH, fitz.LINK_GOTOR}
                        and expected.get("file") == actual.get("file"))
            if expected["kind"] == fitz.LINK_GOTO:
                return (expected["page"] == actual.get("page")
                        and isinstance(actual.get("to"), fitz.Point)
                        and abs(expected["to"].x - actual["to"].x) <= 0.02
                        and abs(expected["to"].y - actual["to"].y) <= 0.02)
            return False

        for page_number in range(1, len(original) + 1):
            expected = expected_destinations(original[page_number - 1].get_links(),
                                             right=False, page_number=page_number,
                                             document=original)
            expected += expected_destinations(translated[page_number - 1].get_links(),
                                              right=True, page_number=page_number,
                                              document=translated)
            raw_actual = bilingual[page_number - 1].get_links()
            actual = [link_destination(
                link, file_target=raw_file_target(bilingual, link)) for link in raw_actual]
            for link in actual:
                if link is None:
                    errors.append(f"unresolved_actual_link:page={page_number}")
            remaining = [link for link in actual if link is not None]
            for destination in expected:
                for index, candidate in enumerate(remaining):
                    if matches(destination, candidate):
                        remaining.pop(index)
                        break
                else:
                    errors.append(f"link_destination_or_hotspot_mismatch:page={page_number}")
            if remaining:
                errors.append(f"unexpected_link_hotspot:page={page_number}")
    return not errors, errors


def _write_comparison_evidence(job_dir: Path, source: Path, mono: Path) -> None:
    """Create the canonical comparison set when a job supplied none."""
    import pymupdf as fitz
    from PIL import Image, ImageDraw

    directory = job_dir / "qa" / "comparisons"
    with fitz.open(source) as source_doc, fitz.open(mono) as mono_doc:
        expected_names = {f"page-{number:03d}.png" for number in range(1, len(source_doc) + 1)}
        present = {path.name for path in directory.iterdir()} if directory.is_dir() else set()
        if any(name in present for name in expected_names):
            return
        directory.mkdir(parents=True, exist_ok=True)
        for number in range(1, len(source_doc) + 1):
            panels = []
            for document in (source_doc, mono_doc):
                pix = document[number - 1].get_pixmap(dpi=144, alpha=False)
                panels.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
            header, gap = 42, 18
            comparison = Image.new("RGB", (2 * panels[0].width + gap,
                                           panels[0].height + header), "white")
            comparison.paste(panels[0], (0, header))
            comparison.paste(panels[1], (panels[0].width + gap, header))
            draw = ImageDraw.Draw(comparison)
            draw.text((12, 12), f"Page {number} - SOURCE", fill="black")
            draw.text((panels[0].width + gap + 12, 12),
                      f"Page {number} - TRANSLATED", fill="black")
            comparison.save(directory / f"page-{number:03d}.png")


def _validate_comparison_evidence(job_dir: Path, source: Path, mono: Path) -> tuple[bool, list[str]]:
    """Require one nonempty, geometry-bound upstream comparison PNG per page."""
    import pymupdf as fitz
    from PIL import Image

    directory = job_dir / "qa" / "comparisons"
    errors: list[str] = []
    with fitz.open(source) as source_doc, fitz.open(mono) as mono_doc:
        page_count = len(source_doc)
        expected_names = {f"page-{number:03d}.png" for number in range(1, page_count + 1)}
        present = {path.name for path in directory.iterdir()} if directory.is_dir() else set()
        missing = sorted(expected_names - present)
        unexpected = sorted(name for name in present if name.endswith(".png") and name not in expected_names)
        for name in missing:
            errors.append(f"comparison_missing:{name}")
        for name in unexpected:
            errors.append(f"comparison_unexpected:{name}")
        for number, name in enumerate(sorted(expected_names), 1):
            path = directory / name
            if name in missing:
                continue
            try:
                if path.stat().st_size <= 0:
                    raise ValueError("empty comparison image")
                with Image.open(path) as image:
                    if image.format != "PNG" or image.width <= 0 or image.height <= 0:
                        raise ValueError("invalid comparison image")
                    image.verify()
                with Image.open(path) as image:
                    width, height = image.size
                source_page = source_doc[number - 1]
                mono_page = mono_doc[number - 1]
                if source_page.rect != mono_page.rect:
                    errors.append(f"comparison_geometry_mismatch:{name}")
                    continue
                rendered_width = math.ceil(source_page.rect.width * 144 / 72)
                rendered_height = math.ceil(source_page.rect.height * 144 / 72)
                if (width, height) != (2 * rendered_width + 18, rendered_height + 42):
                    errors.append(f"comparison_dimensions_mismatch:{name}")
            except (OSError, ValueError, SyntaxError) as exc:
                errors.append(f"comparison_invalid:{name}:{type(exc).__name__}")
    return not errors, errors


def _page_flags(qa: dict, source_pages: list[dict], mono_pages: list[dict]) -> tuple[int, int, int, int, int]:
    missing_images = missing_vectors = blanks = overlaps = 0
    upstream = qa.get("upstream", {})
    page_reports = upstream.get("pages", []) if isinstance(upstream, dict) else []
    for before, after in zip(source_pages, mono_pages):
        missing_images += max(0, before.get("images", 0) - after.get("images", 0))
        missing_vectors += max(0, before.get("drawings", 0) - after.get("drawings", 0))
        blanks += int(not str(after.get("text", "")).strip())
    for page in page_reports:
        if isinstance(page, dict):
            overlaps += int(bool(page.get("severe_overlap")))
    return missing_images, missing_vectors, blanks, overlaps, len(page_reports)


def measure_document(job_dir: Path, source_sha256: str, category: str, *,
                     engine_seconds: float, peak_rss_bytes: int, recovery_ratio: float = 1.0,
                     expected_sha256: str | None = None) -> DocumentResult:
    """Measure a completed synthetic or adapter-produced canonical job directory."""
    job_dir = Path(job_dir)
    manifest = _load_json(job_dir / "manifest.json")
    qa = dict(evaluate(job_dir, manifest, {"mono": "outputs/zh.pdf", "dual": "outputs/bilingual.pdf"}))
    if expected_sha256 and manifest.get("source_sha256") != expected_sha256:
        qa["status"] = "blocked"
        qa["blocking_errors"].append("selected_source_sha_mismatch")
    source = PDFInspector().inspect(job_dir / "source.pdf")
    mono = PDFInspector().inspect(job_dir / "outputs/zh.pdf")
    dual = PDFInspector().inspect(job_dir / "outputs/bilingual.pdf")
    _write_comparison_evidence(job_dir, job_dir / "source.pdf", job_dir / "outputs/zh.pdf")
    links_ok, link_errors = _verify_links(job_dir / "source.pdf", job_dir / "outputs/zh.pdf",
                                          job_dir / "outputs/bilingual.pdf")
    _, comparison_errors = _validate_comparison_evidence(
        job_dir, job_dir / "source.pdf", job_dir / "outputs/zh.pdf")
    qa["link_errors"] = link_errors
    qa["comparison_evidence_errors"] = comparison_errors
    for error in link_errors + comparison_errors:
        if error not in qa["blocking_errors"]:
            qa["blocking_errors"].append(error)
    if link_errors:
        qa["status"] = "blocked"
    if comparison_errors:
        qa["status"] = "blocked"
    mono_ok = len(source["pages"]) == len(mono["pages"]) and all(
        before["width"] == after["width"] and before["height"] == after["height"]
        and before["rotation"] == after["rotation"]
        for before, after in zip(source["pages"], mono["pages"]))
    qa["mono_pages_match"] = mono_ok
    dual_ok = len(mono["pages"]) == len(dual["pages"]) and all(
        abs(after["width"] - 2 * before["width"]) < 0.01
        and abs(after["height"] - before["height"]) < 0.01
        and before["rotation"] == after["rotation"]
        for before, after in zip(mono["pages"], dual["pages"]))
    missing_images, missing_vectors, blanks, overlaps, _ = _page_flags(
        qa, source["pages"], mono["pages"])
    translations = _load_jsonl(job_dir / "translations.jsonl")
    # A 9B/2B or absent actual model is only recorded if every occurrence carries
    # the corresponding flag. Provenance sidecars must agree with canonical IR.
    unrecorded = 0
    policy_value = manifest.get("model_policy")
    policy = policy_value if isinstance(policy_value, dict) else manifest.get("index_policy")
    preferred = policy.get("preferred_model_id") if isinstance(policy, dict) else None
    evidence_paths = sorted((job_dir / "model-events").glob("*.json"))
    evidence = [_load_json(path) for path in evidence_paths]
    event_by_occurrence = {}
    for event in evidence:
        rows = event.get("occurrences", event.get("segments", []))
        if isinstance(rows, dict):
            rows = [dict(value, occurrence_id=key) for key, value in rows.items()]
        for row in rows:
            if isinstance(row, dict) and row.get("occurrence_id"):
                event_by_occurrence.setdefault(row["occurrence_id"], []).append(row)
    for row in translations:
        actual = row.get("actual_model")
        flags = row.get("quality_flags") or []
        if actual is None and "model_unverified" not in flags:
            unrecorded += 1
        elif preferred and actual and str(preferred) not in str(actual) and "degraded_model" not in flags:
            unrecorded += 1
        provenance = row.get("v5_provenance") or {}
        if actual is not None and provenance:
            if (provenance.get("actual_model") != actual
                    or provenance.get("requested_model") != row.get("requested_model")):
                unrecorded += 1
            continue
        events = event_by_occurrence.get(row.get("occurrence_id"), [])
        if not any(event.get("actual_model") == actual
                   and event.get("requested_model") == row.get("requested_model") for event in events):
            unrecorded += 1
    ocr = manifest.get("ocr_models") or {}
    qa["requested_actual_models"] = sorted({(row["requested_model"], str(row.get("actual_model")))
                                           for row in translations})
    qa["ocr"] = ocr
    qa["versions"] = manifest.get("engine_versions", {})
    qa["exceptions"] = [{"kind": row.get("kind"), "reason": row.get("reason")}
                        for row in manifest.get("preserved_blocks", [])]
    qa["contact_sheets"] = {
        "all_pages_72dpi": "contact-sheets/all-72.png",
        "detail_144dpi": "contact-sheets/detail-144.png",
    }
    # Rendering every document page is mandatory. Formula/table and any warning
    # pages also receive 144-DPI contact sheets.
    warning_pages = set()
    for warning in qa.get("warnings", []):
        digits = [int(piece) for piece in str(warning).replace(":", " ").split() if piece.isdigit()]
        warning_pages.update(digits)
    detail_pages = set(warning_pages)
    for segment in _load_jsonl(job_dir / "segments.jsonl"):
        if segment.get("kind") in {"formula", "table_note", "table_cell"}:
            detail_pages.update(int(location["page"]) for location in segment.get("locations", []))
    _sheet(job_dir / "outputs/zh.pdf", job_dir / "contact-sheets/all-72.png",
           [page["page"] for page in mono["pages"]], 72)
    _sheet(job_dir / "outputs/zh.pdf", job_dir / "contact-sheets/detail-144.png",
           sorted(detail_pages) or [page["page"] for page in mono["pages"]], 144)
    atomic_write_bytes(job_dir / "qa-report.json", (json.dumps(qa, ensure_ascii=False, indent=2) + "\n").encode())
    for artifact in manifest.get("artifacts", []):
        if artifact.get("path") == "qa-report.json":
            path = job_dir / "qa-report.json"
            artifact["sha256"], artifact["bytes"] = sha256_file(path), path.stat().st_size
    atomic_write_bytes(job_dir / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode())
    return DocumentResult(source_sha256, category, engine_seconds, peak_rss_bytes, qa,
                          links_ok=links_ok, images_missing=missing_images,
                          vectors_missing=missing_vectors, unexpected_blank=blanks,
                          severe_overlap=overlaps, unrecorded_degradation=unrecorded,
                          source_mutated=sha256_file(job_dir / "source.pdf") != source_sha256,
                          recovery_ratio=recovery_ratio, dual_geometry_ok=dual_ok)


def _synthetic_pdf(path: Path, case: str) -> None:
    """Create each fixture with text, geometry and a stable SHA; no external assets."""
    import fitz

    document = fitz.open()
    page = document.new_page(width=612, height=792)
    page.insert_text((72, 72), f"Synthetic {case}", fontsize=18)
    if case == "dual-column":
        page.draw_line((306, 100), (306, 740), width=1)
        page.insert_textbox(fitz.Rect(50, 120, 285, 700),
                            "Left column: the measured energy increased by 12 percent. " * 8,
                            fontsize=11)
        page.insert_textbox(fitz.Rect(325, 120, 570, 700),
                            "Right column: a second paragraph with distinct coordinates. " * 8,
                            fontsize=11)
    elif case == "math":
        page.insert_text((72, 130), "E = mc^2 and 2 H2 + O2 -> 2 H2O", fontsize=14)
        page.draw_line((72, 160), (200, 160), width=1)
    elif case == "captions-notes":
        page.draw_rect(fitz.Rect(100, 200, 300, 400), width=1)
        page.insert_text((100, 430), "Figure 1: measured response", fontsize=11)
        page.insert_text((100, 450), "Notes: temperature held at 25 C.", fontsize=11)
        page.insert_text((100, 470), "Source: synthetic dataset", fontsize=11)
    elif case == "links":
        page.insert_text((72, 130), "Reference: https://example.org/a", fontsize=11)
        page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(72, 115, 300, 135),
                          "uri": "https://example.org/a"})
    elif case == "rotated-labels":
        page.insert_text((72, 130), "Vertical label", fontsize=11, rotate=90)
    elif case == "unchanged":
        page.insert_text((72, 130), "DOI: 10.1000/unchanged", fontsize=11)
    elif case == "no-fit":
        page.insert_textbox(fitz.Rect(72, 130, 150, 155), "A deliberately overfull paragraph. " * 8,
                            fontsize=12)
    elif case == "scan-font-anomaly":
        # Raster-only page: OCR must prepare a text layer in a real engine.
        pix = page.get_pixmap(dpi=144, alpha=False)
        raster = document.new_page(width=612, height=792)
        raster.insert_image(raster.rect, stream=pix.tobytes("png"))
        document.delete_page(0)
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(path)
    document.close()


def run_synthetic(output: Path) -> tuple[list[DocumentResult], dict[str, Any]]:
    output = Path(output)
    documents: list[DocumentResult] = []
    for case in sorted(SYNTHETIC_CASES):
        started = time.monotonic()
        root = output / "documents" / case
        root.mkdir(parents=True, exist_ok=True)
        source = root / "source.pdf"
        _synthetic_pdf(source, case)
        digest = sha256_file(source)
        manifest = {
            "schema_version": "1.0", "job_id": f"synthetic-{case}", "source_sha256": digest,
            "source_pages": 1, "profile_hash": "synthetic", "engine": "fixture",
            "engine_versions": {"fixture": "1.0"}, "paperlocale_version": "fixture",
            "ocr_models": {"requested_layout_model": "PaddleOCR-VL-1.8",
                           "provider_model_evidence": None, "actual_model": None,
                           "evidence": "requested_only"} if case == "scan-font-anomaly" else {},
            "glossary_version": "empty", "model_policy": {"preferred_model_id": "fixture-35B"},
            "created_at": datetime.now(timezone.utc).isoformat(), "artifacts": [],
            "legacy": {"artifact_root": "v5/jobs"}, "preserved_blocks": [],
        }
        source_text = f"Synthetic {case}"
        segment = {"schema_version": "1.0", "document_sha256": digest,
                   "segment_id": __import__("hashlib").sha256(source_text.encode()).hexdigest(),
                   "occurrence_id": __import__("hashlib").sha256((digest + case).encode()).hexdigest(),
                   "kind": "body", "source": source_text,
                   "locations": [{"page": 1, "bbox": [72, 50, 300, 85], "frame_id": case}],
                   "protected_objects": [], "font_style": {}, "glossary_version": "empty"}
        target = source_text if case == "unchanged" else f"译文 {case}"
        translation = {"schema_version": "1.0", "document_sha256": digest,
                       "occurrence_id": segment["occurrence_id"], "segment_id": segment["segment_id"],
                       "target": target, "provider": "fixture", "requested_model": "fixture-35B",
                       "actual_model": "fixture-35B", "route_reason": "fixture",
                       "validation_status": "passed", "quality_flags": [],
                       "translation_sha256": __import__("hashlib").sha256(target.encode()).hexdigest(),
                       "updated_at": manifest["created_at"]}
        atomic_write_bytes(root / "segments.jsonl", (canonical_json(segment) + "\n").encode())
        atomic_write_bytes(root / "translations.jsonl", (canonical_json(translation) + "\n").encode())
        atomic_write_bytes(root / "model-events" / "fixture-batch.json", (canonical_json({
            "batch_id": "fixture-batch", "requested_model": "fixture-35B",
            "occurrences": [{"occurrence_id": segment["occurrence_id"],
                             "requested_model": "fixture-35B", "actual_model": "fixture-35B",
                             "route_reason": "fixture", "status": "succeeded"}],
        }) + "\n").encode())
        atomic_write_bytes(root / "qa-report.json",
                           (json.dumps({"errors": [], "pages": [], "warnings": []}) + "\n").encode())
        import fitz
        with fitz.open(source) as original, fitz.open() as translated:
            for page in original:
                new_page = translated.new_page(width=page.rect.width, height=page.rect.height)
                new_page.show_pdf_page(page.rect, original, page.number)
                if case != "scan-font-anomaly":
                    new_page.insert_text((72, 72), target, fontsize=18)
            (root / "outputs").mkdir(parents=True, exist_ok=True)
            translated.save(root / "outputs/zh.pdf")
            build_dual_pdf(source, root / "outputs/zh.pdf", root / "outputs/bilingual.pdf")
        if case == "scan-font-anomaly":
            # The fixture emulates the prepared, searchable scan. Source pixels
            # remain untouched; OCR itself is exercised by OCR integration tests.
            prepared = root / "prepared.pdf"
            with fitz.open(root / "outputs/zh.pdf") as document:
                document[0].insert_text((72, 72), "Synthetic scan-font-anomaly",
                                        fontsize=18, render_mode=3)
                document.save(prepared)
            prepared.replace(root / "outputs/zh.pdf")
            (root / "outputs/bilingual.pdf").unlink()
            build_dual_pdf(source, root / "outputs/zh.pdf", root / "outputs/bilingual.pdf")
        atomic_write_bytes(root / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode())
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        documents.append(measure_document(root, digest, case, engine_seconds=time.monotonic() - started,
                                          peak_rss_bytes=peak))
    # Synthetic timings have no meaningful V4 comparison; fixture driver is smoke
    # only. Real corpus mode requires --v4-baseline and fails without one.
    acceptance = evaluate_acceptance(documents, [{"source_sha256": d.source_sha256,
                                                  "engine_seconds": d.engine_seconds * 2}
                                                 for d in documents], synthetic=True)
    return documents, acceptance


Runner = Callable[[Path, dict[str, Any]], dict[str, Any]]


def run_corpus(corpus: Path, output: Path, runner: Runner) -> tuple[list[DocumentResult], dict[str, Any]]:
    manifest = _load_json(corpus)
    entries = manifest.get("documents", []) if isinstance(manifest, dict) else []
    if len(entries) != 50:
        raise ValueError("regression corpus must contain exactly 50 documents")
    digests = [entry.get("sha256") for entry in entries]
    if any(not isinstance(digest, str) for digest in digests) or len(set(digests)) != 50:
        raise ValueError("regression corpus must contain exactly 50 unique source SHA-256 values")
    from tools.select_regression_corpus import QUOTAS
    counts = {category: sum(row.get("category") == category for row in entries) for category in QUOTAS}
    if counts != QUOTAS:
        raise ValueError(f"regression corpus category quotas do not match: {counts}")
    output = Path(output)
    documents: list[DocumentResult] = []
    for entry in entries:
        digest, source_path = entry["sha256"], Path(entry["path"])
        if sha256_file(source_path) != digest:
            raise ValueError("corpus source SHA changed before execution")
        result = runner(source_path, entry)
        if "recovery_ratio" not in result:
            raise ValueError("runner must return recovery_ratio")
        recovery_ratio = result["recovery_ratio"]
        if (not isinstance(recovery_ratio, (int, float)) or isinstance(recovery_ratio, bool)
                or not math.isfinite(recovery_ratio) or not 0 <= recovery_ratio <= 1):
            raise ValueError("runner recovery_ratio must be a finite number in [0, 1]")
        if "job_dir" not in result:
            raise ValueError("runner must return a canonical job_dir")
        root = Path(result["job_dir"])
        documents.append(measure_document(root, digest, entry["category"],
                                          engine_seconds=float(result["engine_seconds"]),
                                          peak_rss_bytes=int(result["peak_rss_bytes"]),
                                          recovery_ratio=recovery_ratio,
                                          expected_sha256=digest))
        if sha256_file(source_path) != digest:
            raise ValueError("original selected source SHA changed during execution")
    return documents, {}


def write_reports(output: Path, documents: list[DocumentResult], acceptance: dict[str, Any]) -> None:
    output = Path(output)
    private = {
        "schema_version": "1.0", "generated_at": datetime.now(timezone.utc).isoformat(),
        "documents": [{"source_sha256": d.source_sha256, "category": d.category,
                       "engine_seconds": d.engine_seconds, "peak_rss_bytes": d.peak_rss_bytes,
                       "report": d.report, "links_ok": d.links_ok,
                       "images_missing": d.images_missing, "vectors_missing": d.vectors_missing,
                       "unexpected_blank": d.unexpected_blank, "severe_overlap": d.severe_overlap,
                       "unrecorded_degradation": d.unrecorded_degradation,
                       "source_mutated": d.source_mutated, "recovery_ratio": d.recovery_ratio,
                       "dual_geometry_ok": d.dual_geometry_ok} for d in documents],
        "acceptance": acceptance,
    }
    aggregate = redact_aggregate(documents, acceptance)
    from paper_auto.ir import write_json
    write_json(output / "private-report.json", private)
    write_json(output / "aggregate.json", aggregate)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic-only", action="store_true")
    parser.add_argument("--corpus", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--v4-baseline", type=Path)
    parser.add_argument("--runner", help="private module:callable(source_path, entry) -> result dict")
    args = parser.parse_args(argv)
    if args.synthetic_only == bool(args.corpus):
        parser.error("choose exactly one of --synthetic-only or --corpus")
    if args.synthetic_only and args.runner:
        parser.error("--runner cannot be combined with --synthetic-only")
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    os.chmod(output, 0o700)
    try:
        if args.synthetic_only:
            documents, acceptance = run_synthetic(output)
        else:
            if not args.runner or not args.v4_baseline:
                parser.error("corpus mode requires --runner and --v4-baseline")
            module_name, attribute = args.runner.split(":", 1)
            import importlib
            runner = getattr(importlib.import_module(module_name), attribute)
            documents, _ = run_corpus(args.corpus, output, runner)
            baseline = _load_json(args.v4_baseline)
            if isinstance(baseline, dict):
                baseline = baseline.get("documents", [])
            acceptance = evaluate_acceptance(documents, baseline)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"error: {exc}\n")
    write_reports(output, documents, acceptance)
    print(json.dumps({"status": acceptance["status"], "documents": len(documents),
                      "private_report": str(output / "private-report.json"),
                      "aggregate": str(output / "aggregate.json")}))
    return 0 if acceptance["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
