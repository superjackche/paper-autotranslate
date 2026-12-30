"""Single publication quality gate for canonical IR and verified PDF outputs."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..ir import (
    IRValidationError,
    resolve_artifact,
    sha256_file,
    validate_segment,
    validate_translation,
    verify_artifacts,
)
from .scientific import check_scientific

ELIGIBLE_KINDS = {"body", "caption", "table_note", "figure_note"}
PRESERVED_ROUTES = {
    "body_preserved",
    "table_cell_preserved",
    "reference_preserved",
    "caption_preserved",
    "table_note_preserved",
    "figure_note_preserved",
}
SHA256 = re.compile(r"^[0-9a-f]{64}$")
QA_FIELDS = {
    "schema_version", "status", "blocking_errors", "warnings", "coverage", "protected",
    "quantities", "pages", "models", "ocr", "engine", "source_sha256", "output_sha256",
    "generated_at",
}


class QAReport(dict):
    @property
    def status(self) -> str:
        return self["status"]


def preserved_verbatim(segment: dict | None, translation: dict) -> bool:
    """True when the engine delivered the untouched source on purpose.

    Such a segment was never sent to a model, so it has neither a provider
    event nor a translation verdict to verify; demanding one blocked papers
    over page numbers, table values and code fragments. A preserved route that
    changed the text, claims a model, or mismatched the segment's kind is not
    exempt: it still has to prove which model produced the change.
    """
    if not isinstance(segment, dict):
        return False
    if translation.get("actual_model") is not None:
        return False
    route = translation.get("route_reason")
    if route not in PRESERVED_ROUTES:
        return False
    kind = segment.get("kind")
    if kind:
        if kind in ELIGIBLE_KINDS and route == "body_preserved":
            pass
        elif route != f"{kind}_preserved":
            return False
    return (translation.get("target") or "") == (segment.get("source") or "")


def has_valid_review_evidence(translation: dict) -> bool:
    """True only when review provenance carries a complete succeeded verdict."""
    review = (translation.get("v5_provenance") or {}).get("review_evidence") or {}
    return bool(
        review.get("actual_model")
        and review.get("decision") in {"accept", "revise"}
        and review.get("status") == "succeeded"
    )


class PDFInspector:
    """Small injectable PDF boundary; production uses PyMuPDF plus Poppler/qpdf."""

    def inspect(self, path: Path) -> dict[str, Any]:
        import pymupdf as fitz

        with fitz.open(path) as document:
            return {
                "pages": [self._page(page, number) for number, page in enumerate(document, 1)],
                "fonts": sorted({font[3] for page in document for font in page.get_fonts()}),
            }

    @staticmethod
    def _is_visible_drawing(item: Any, page_rect: Any) -> bool:
        if not isinstance(item, dict):
            return True
        rect = item.get("rect")
        if rect is None:
            return True
        # Exclude sub-pixel/0x0 degenerate paths and origin-corner artifacts
        # (e.g. 0.5pt TikZ/PGFPlots origin dots straddling (0, H)) while keeping
        # all real vector curves, shapes, and horizontal/vertical rules/hairlines.
        if (
            rect.x1 < page_rect.x0
            or rect.x0 > page_rect.x1
            or rect.y1 < page_rect.y0
            or rect.y0 > page_rect.y1
        ):
            return False
        vis_w = max(0.0, min(rect.x1, page_rect.x1) - max(rect.x0, page_rect.x0))
        vis_h = max(0.0, min(rect.y1, page_rect.y1) - max(rect.y0, page_rect.y0))
        return vis_w > 0.6 or vis_h > 0.6

    @staticmethod
    def _visible_drawing_key(item: Any) -> Any:
        if not isinstance(item, dict):
            return ("raw", id(item))
        rect = item.get("rect")
        if rect is None:
            return ("norect", id(item))

        def _norm_color(val: Any) -> Any:
            if val is None or isinstance(val, (int, float, str, bool)):
                return val
            if isinstance(val, (list, tuple)):
                return tuple(round(float(v), 3) if isinstance(v, (int, float)) else repr(v) for v in val)
            return repr(val)

        return (
            round(float(rect.x0), 1),
            round(float(rect.y0), 1),
            round(float(rect.x1), 1),
            round(float(rect.y1), 1),
            _norm_color(item.get("fill")),
            _norm_color(item.get("color")),
            len(item.get("items") or ()),
        )

    def _page(self, page: Any, number: int) -> dict[str, Any]:
        page_rect = page.rect
        # paper-v5 runtime-guards v1: vector drawing ops
        visible_drawings = [
            item for item in page.get_drawings()
            if self._is_visible_drawing(item, page_rect)
        ]
        return {
            "page": number,
            "width": float(page_rect.width),
            "height": float(page_rect.height),
            "rotation": int(page.rotation),
            "text": page.get_text(),
            "images": _image_paint_count(page),
            "image_only": (
                sorted(item["digest"].hex() for item in page.get_image_info(hashes=True))
                if not page.get_text().strip() and any(
                    item[0] == "fill-image" for item in page.get_bboxlog()
                ) else []
            ),
            "drawings": len({
                self._visible_drawing_key(item)
                for item in visible_drawings
            }),
            "drawing_ops": len(visible_drawings),
            "links": [
                {"kind": link["kind"], "uri": link.get("uri"),
                 "page": (link.get("page", -1) + 1) if link["kind"] == 1 else None,
                 "to": link.get("to")}
                for link in page.get_links()
            ],
        }


def _image_paint_count(page: Any) -> int:
    """Count real image painting ops; gradient shading fills (fill-shade) are
    reported as synthetic xref-0 images by PyMuPDF's get_image_info()."""
    # paper-v5 runtime-guards v3: shading pseudo-images
    if not hasattr(page, "get_bboxlog"):
        return len(page.get_image_info())
    return sum(
        1 for kind, _ in page.get_bboxlog()
        if kind in ("fill-image", "fill-imgmask")
    )


def _vectors_preserved(before: dict, after: dict) -> bool:
    """A re-encoded PDF may cross a dedup-key rounding boundary without losing
    any drawing path; accept preservation of either metric."""
    if after["drawings"] >= before["drawings"]:
        return True
    before_ops = before.get("drawing_ops", before["drawings"])
    after_ops = after.get("drawing_ops", after["drawings"])
    return after_ops >= before_ops


def _pdf_signature(value: dict) -> dict:
    return {
        "pages": len(value["pages"]),
        "widths": [round(page["width"], 3) for page in value["pages"]],
        "heights": [round(page["height"], 3) for page in value["pages"]],
        "rotations": [page["rotation"] for page in value["pages"]],
        "images": [page["images"] for page in value["pages"]],
        "drawings": [page["drawings"] for page in value["pages"]],
        "links": [page["links"] for page in value["pages"]],
    }


def _run_pdf_checks(paths: list[Path], runner: Callable | None) -> tuple[list[str], list[dict]]:
    errors: list[str] = []
    pages: list[dict] = []
    runner = runner or subprocess.run
    for path in paths:
        qpdf = shutil.which("qpdf")
        if qpdf:
            result = runner([qpdf, "--check", str(path)], capture_output=True, text=True, timeout=120)
            if result.returncode:
                errors.append(f"qpdf_check_failed:{path.name}")
        poppler = shutil.which("pdftotext")
        if poppler:
            result = runner([poppler, str(path), "-"], capture_output=True, timeout=120)
            if result.returncode:
                errors.append(f"poppler_check_failed:{path.name}")
            elif not result.stdout.strip():
                errors.append(f"blank_pdf:{path.name}")
    return errors, pages


def evaluate(
    job_dir: Path,
    manifest: dict,
    outputs: dict,
    *,
    inspector: PDFInspector | None = None,
    command_runner: Callable | None = None,
    now: datetime | None = None,
) -> QAReport:
    """Aggregate upstream QA, IR evidence, PDF geometry and model provenance.

    ``outputs`` maps kind to its relative artifact path and/or a record containing
    ``path``, ``sha256``, ``bytes``. Any malformed or inconsistent evidence blocks.
    """
    root = Path(job_dir)
    errors: list[str] = []
    warnings: list[str] = []
    inspector = inspector or PDFInspector()
    source_sha = manifest.get("source_sha256", "")
    if not SHA256.fullmatch(str(source_sha)):
        errors.append("source_sha_missing")
    if not outputs or set(outputs) - {"mono", "dual"}:
        errors.append("outputs_missing_or_invalid")

    errors.extend(_run_pdf_checks([resolve_artifact(root, _output_path(value))
                                   for value in outputs.values()], command_runner)[0])
    inspected: dict[str, dict] = {}
    output_records: dict[str, dict] = {}
    output_sha = ""
    for kind, value in outputs.items():
        relative = _output_path(value)
        try:
            path = resolve_artifact(root, relative)
            if not path.is_file():
                raise FileNotFoundError(relative)
            actual_sha = sha256_file(path)
            output_records[kind] = {"path": relative, "sha256": actual_sha, "bytes": path.stat().st_size}
            inspected[kind] = inspector.inspect(path)
        except (OSError, ValueError, IRValidationError) as exc:
            errors.append(f"output_unreadable:{kind}:{type(exc).__name__}")
            continue
        expected = value.get("sha256") if isinstance(value, dict) else None
        if expected and expected != actual_sha:
            errors.append(f"output_sha_mismatch:{kind}")
        if "mono" in inspected and kind == "dual":
            mono = inspected["mono"]
            dual = inspected[kind]
            if len(mono["pages"]) != len(dual["pages"]):
                errors.append("dual_page_count_mismatch")
            for left, right in zip(mono["pages"], dual["pages"]):
                if (abs(right["width"] - 2 * left["width"]) > 0.01
                        or abs(right["height"] - left["height"]) > 0.01
                        or right["rotation"] != left["rotation"]):
                    errors.append("dual_geometry_mismatch")
                    break
    if output_records:
        output_sha = hashlib.sha256(json.dumps({kind: record["sha256"]
                                                for kind, record in output_records.items()},
                                               sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    try:
        source = root / "source.pdf"
        source_inspected = inspector.inspect(source) if source.is_file() else None
        if source_inspected is None:
            errors.append("source_pdf_missing")
        elif sha256_file(source) != source_sha:
            errors.append("source_pdf_sha_mismatch")
        for kind, value in inspected.items():
            if source_inspected is None:
                continue
            if len(value["pages"]) != len(source_inspected["pages"]):
                errors.append(f"output_page_count_mismatch:{kind}")
            for before, after in zip(source_inspected["pages"], value["pages"]):
                if kind == "mono" and (abs(before["width"] - after["width"]) > 0.01
                                       or abs(before["height"] - after["height"]) > 0.01
                                       or before["rotation"] != after["rotation"]):
                    errors.append("mono_geometry_mismatch")
                    break
                if after["images"] < before["images"]:
                    errors.append(f"images_missing:{kind}:{after['page']}")
                    break
                if not _vectors_preserved(before, after):
                    errors.append(f"vectors_missing:{kind}:{after['page']}")
                    break
                if not after["text"].strip() and not (
                    not before["text"].strip()
                    and before.get("image_only")
                    and after.get("image_only") == sorted(
                        before["image_only"] * (2 if kind == "dual" else 1)
                    )
                ):
                    errors.append(f"blank_page:{kind}:{after['page']}")
                    break
    except (OSError, ValueError, IRValidationError) as exc:
        errors.append(f"source_pdf_unreadable:{type(exc).__name__}")

    upstream = {}
    upstream_candidates = ["qa/qa_report.json", "qa-report.json"]
    if manifest.get("engine") == "paperlocale":
        upstream_candidates.insert(0, "paperlocale/qa/qa_report.json")
    for relative in upstream_candidates:
        path = root / relative
        if path.is_file():
            try:
                upstream = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, UnicodeDecodeError):
                errors.append("upstream_qa_unreadable")
            break
    if not upstream and manifest.get("engine") == "babeldoc":
        upstream = {"errors": [], "engine_evidence": "stage_capture_and_independent_checks"}
    if not upstream:
        errors.append("upstream_qa_missing")
    elif upstream.get("errors"):
        errors.extend(f"paperlocale_error:{item}" for item in upstream["errors"])

    segments = _read_rows(root / "segments.jsonl", "segments", errors)
    translations = _read_rows(root / "translations.jsonl", "translations", errors)
    eligible = {row.get("occurrence_id"): row for row in segments if row.get("kind") in ELIGIBLE_KINDS}
    by_occurrence: dict[str, dict] = {}
    quantity_expected = quantity_matched = 0
    for segment in eligible.values():
        try:
            validate_segment(segment)
        except (IRValidationError, KeyError, TypeError) as exc:
            errors.append(f"invalid_segment:{type(exc).__name__}")
    for translation in translations:
        try:
            validate_translation(translation)
        except (IRValidationError, KeyError, TypeError) as exc:
            errors.append(f"invalid_translation:{type(exc).__name__}")
            continue
        occurrence = translation["occurrence_id"]
        if occurrence in by_occurrence:
            errors.append(f"duplicate_translation:{occurrence}")
        by_occurrence[occurrence] = translation
    for occurrence, segment in eligible.items():
        translation = by_occurrence.get(occurrence)
        if translation is None:
            errors.append(f"translation_missing:{occurrence}")
            continue
        if translation.get("segment_id") != segment.get("segment_id"):
            errors.append(f"translation_segment_mismatch:{occurrence}")
        preserved = preserved_verbatim(segment, translation)
        if not preserved and translation.get("validation_status") != "passed":
            errors.append(f"translation_not_passed:{occurrence}")
        actual = translation.get("actual_model")
        flags = translation.get("quality_flags") or []
        if actual is None:
            if not preserved and not has_valid_review_evidence(translation):
                errors.append(f"model_unverified:{occurrence}")
        elif not translation.get("provider") or not translation.get("requested_model"):
            errors.append(f"model_provenance_missing:{occurrence}")
        policy = manifest.get("model_policy")
        if isinstance(policy, dict):
            preferred = policy.get("preferred_model_id")
            if preferred and actual and str(preferred) not in str(actual):
                if "degraded_model" not in flags:
                    errors.append(f"degraded_model_unrecorded:{occurrence}")
                warnings.append("degraded_model")
        report = check_scientific(segment.get("source", ""), translation.get("target", ""),
                                  protected=segment.get("protected_objects") or [])
        quantity_expected += report.expected
        quantity_matched += report.matched
        errors.extend(f"scientific:{occurrence}:{error}" for error in report.errors)

    models = dict(Counter(
        str(row.get("actual_model")) if row.get("actual_model") is not None else "unverified"
        for row in translations
    ))
    ocr = manifest.get("ocr_models") or {}
    if ocr and ocr.get("fallback_reason"):
        warnings.append("ocr_fallback")
    if ocr:
        warnings.append("ocr_used")
    engine = {
        "name": manifest.get("engine", ""),
        "evidence": ("stage_capture_and_independent_checks"
                     if manifest.get("engine") == "babeldoc" else "paperlocale_qa_and_independent_checks"),
        "engine_evidence": upstream.get("engine_evidence", "paperlocale"),
        "fonts": sorted({font for value in inspected.values() for font in value.get("fonts", [])}),
    }
    if manifest.get("engine") == "babeldoc":
        warnings.append("native_font_policy")
    visual = bool(upstream.get("visual_inspection_required"))
    if visual:
        warnings.append("visual_inspection_required")
    if any(row.get("kind") == "table_cell" for row in segments):
        warnings.append("table_cells_preserved")
    if any(row.get("kind") == "reference" for row in segments):
        warnings.append("references_preserved")

    try:
        verify_artifacts(root, manifest.get("artifacts", []))
    except (IRValidationError, OSError, KeyError, TypeError) as exc:
        errors.append(f"artifact_manifest_mismatch:{type(exc).__name__}")
    pages = [{"page": page["page"], "width": page["width"], "height": page["height"],
              "images": page["images"], "drawings": page["drawings"]}
             for value in inspected.values() for page in value["pages"]]
    report = QAReport(
        schema_version="1.0",
        status="blocked" if errors else "manual_review" if visual else "passed",
        blocking_errors=sorted(set(errors)),
        warnings=sorted(set(warnings)),
        coverage={
            "eligible": len(eligible),
            "translated": sum(1 for occurrence in eligible if by_occurrence.get(occurrence, {}).get(
                "validation_status") == "passed"),
            "preserved_exceptions": len(segments) - len(eligible) + len(manifest.get("preserved_blocks", [])),
        },
        protected={
            "formulas": sum(len(row.get("protected_objects") or []) for row in eligible.values()),
            "objects": sum(len(row.get("protected_objects") or []) for row in segments),
        },
        quantities={"expected": quantity_expected, "matched": quantity_matched},
        pages=pages,
        models=models,
        ocr=ocr,
        engine=engine,
        source_sha256=source_sha,
        output_sha256=output_sha,
        generated_at=(now or datetime.now(timezone.utc)).isoformat(),
    )
    if set(report) != QA_FIELDS:
        raise AssertionError("QA report schema drift")
    return report


def _output_path(value: dict | str) -> str:
    return value["path"] if isinstance(value, dict) else value


def _read_rows(path: Path, label: str, errors: list[str]) -> list[dict]:
    from ..ir import read_jsonl

    try:
        return read_jsonl(path)
    except (OSError, IRValidationError) as exc:
        errors.append(f"{label}_unreadable:{type(exc).__name__}")
        return []
