"""PaperLocale 0.8.20 paragraph adapter with canonical V5 artifacts."""
from __future__ import annotations

import inspect
import json
import shutil
import uuid
from pathlib import Path

from ..ir import map_paperlocale, sha256_file, write_json
from ..postprocess.dual import build_dual_pdf
from .base import EngineContext, RenderedOutputs

FALLBACK_ERRORS = frozenset({
    "unsupported_page_subset",
    "unsupported_rotated_page",
    "paperlocale_preflight_failed",
    "paperlocale_preservation_failed",
    "paperlocale_layout_failed",
    "paperlocale_source_glyph_failed",
})


class PaperLocaleEngineError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _callback_supported() -> bool:
    from paperlocale.preserved_workflow import run_preserved

    return "checkpoint_callback" in inspect.signature(run_preserved).parameters


def _prepare_domain(work_dir: Path) -> Path:
    """Materialize the versioned generic domain inside the job only."""
    candidates = [Path(__file__).resolve().parents[3] / "domains" / "generic-academic",
                  Path(__file__).resolve().parents[4] / "domains" / "generic-academic"]
    source = next((path for path in candidates if (path / "manifest.json").is_file()), None)
    if source is None:
        raise FileNotFoundError("generic-academic domain pack is missing")
    destination = work_dir / "domain"
    destination.mkdir(parents=True, exist_ok=True)
    for name in ("manifest.json", "prompt.txt", "glossary.tsv", "eval_cases.jsonl"):
        shutil.copyfile(source / name, destination / name)
    manifest_path = destination / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["id"] = manifest.get("pack_id", manifest.get("id"))
    manifest.pop("content_sha256", None)
    write_json(manifest_path, manifest)
    return destination


def _archive_upstream_inputs(root: Path) -> None:
    """Retain provider checkpoint inputs before canonical artifacts reuse their names."""
    destination = root / "native-ir"
    destination.mkdir(parents=True, exist_ok=True)
    for name in ("segments.jsonl", "translations.jsonl"):
        source = root / name
        if source.is_file():
            shutil.copyfile(source, destination / f"upstream-{name}")


def _restore_upstream_inputs(root: Path) -> None:
    """Restore provider rows only when canonical artifacts replaced them in-place."""
    for name in ("segments.jsonl", "translations.jsonl"):
        archived = root / "native-ir" / f"upstream-{name}"
        current = root / name
        if not archived.is_file():
            continue
        if current.is_file():
            with current.open(encoding="utf-8") as stream:
                first = next((line for line in stream if line.strip()), None)
            if first is None:
                continue
            row = json.loads(first)
            if "id" in row:
                continue
            if "segment_id" not in row:
                continue
        shutil.copyfile(archived, current)


def _prune_layout_refinements(root: Path, segment_ids: set[str] | None = None,
                              targets_by_id: dict[str, str] | None = None) -> None:
    """Drop layout_refinements entries invalidated by updated or missing translations."""
    refinement_path = root / "layout_refinements.json"
    if not refinement_path.is_file():
        return
    try:
        refinements = json.loads(refinement_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(refinements, dict):
        return
    changed = False
    for sid in list(refinements):
        if segment_ids is not None and sid in segment_ids:
            refinements.pop(sid, None)
            changed = True
            continue
        if targets_by_id is not None:
            entry = refinements.get(sid)
            if not isinstance(entry, dict):
                continue
            current = targets_by_id.get(sid)
            repaired_target = (entry.get("repair") or {}).get("after") if isinstance(entry.get("repair"), dict) else None
            valid_targets = {entry.get("before"), entry.get("after")}
            if repaired_target is not None:
                valid_targets.add(repaired_target)
            if current is None or current not in valid_targets:
                refinements.pop(sid, None)
                changed = True
    if changed:
        write_json(refinement_path, refinements)


def _reconcile_resume_state(root: Path) -> None:
    """Repair mismatched upstream translation sources and stale refinement checkpoints on resume."""
    segments_path = root / "segments.jsonl"
    translations_path = root / "translations.jsonl"
    if not translations_path.is_file():
        _prune_layout_refinements(root, targets_by_id={})
        return
    if not segments_path.is_file():
        return
    try:
        from paperlocale.contracts import read_jsonl, write_jsonl_atomic
    except ImportError:
        return
    try:
        segments = read_jsonl(segments_path)
        translations = read_jsonl(translations_path)
    except (OSError, ValueError):
        return
    canonical_sources = {
        str(row["id"]): str(row["source"])
        for row in segments
        if isinstance(row, dict) and "id" in row and "source" in row
    }
    if not canonical_sources:
        return
    kept = []
    mismatched = []
    for row in translations:
        sid = str(row.get("id", ""))
        if sid in canonical_sources and str(row.get("source", "")) != canonical_sources[sid]:
            mismatched.append(row)
            continue
        kept.append(row)
    if mismatched:
        archive_path = root / "translations.review-source-mismatch.jsonl"
        existing_archive = read_jsonl(archive_path) if archive_path.is_file() else []
        write_jsonl_atomic(archive_path, existing_archive + mismatched)
        write_jsonl_atomic(translations_path, kept)
    targets_by_id = {
        str(row["id"]): str(row.get("target", ""))
        for row in kept
        if isinstance(row, dict) and "id" in row
    }
    _prune_layout_refinements(root, targets_by_id=targets_by_id)


def _copy_upstream_json(root: Path) -> None:
    for name, target in (("layout_plan.json", "layout-plan.json"),
                         ("layout_detection.json", "native-ir/layout_detection.json"),
                         ("source_locations.json", "native-ir/source_locations.json"),
                         ("preservation_report.json", "native-ir/preservation_report.json"),
                         ("segments.jsonl", "segments.jsonl"),
                         ("translations.jsonl", "translations.jsonl"),
                         ("qa/qa_report.json", "qa-report.json")):
        path = root / name
        if path.is_file():
            destination = root / target
            if path.resolve() == destination.resolve():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
    for source, target in (("layout_plan.json", "native-ir/layout_plan.json"),
                           ("preservation_report.json", "native-ir/preservation_report.json")):
        if (root / source).is_file():
            shutil.copyfile(root / source, root / target)


def _rebind_resume_manifest(root: Path, source: Path, source_sha256: str) -> None:
    """Keep a copied run's artifacts inside its current immutable job directory."""
    manifest_path = root / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("source_sha256") != source_sha256:
        raise PaperLocaleEngineError("source_identity_changed",
                                     "Resumed PaperLocale source SHA does not match job identity")
    paths = {
        "source_pdf": source,
        "segments_path": root / "segments.jsonl",
        "translations_path": root / "translations.jsonl",
        "collect_output_dir": root / "collect_output",
        "render_output_dir": root / "render_output",
        "qa_output_dir": root / "qa",
        "rendered_pdf": root / "render_output" / "translated.pdf",
        "layout_plan": root / "layout_plan.json",
        "preservation_report": root / "preservation_report.json",
        "qa_report": root / "qa" / "qa_report.json",
        "reference_map": root / "reference_map.json",
        "passthrough_map": root / "passthrough_map.json",
        "segment_safety_summary": root / "segment_safety_summary.json",
    }
    changed = False
    for key, path in paths.items():
        if key in manifest and manifest[key] != str(path):
            manifest[key] = str(path)
            changed = True
    if manifest.get("status") in {"qa_generated", "accepted"}:
        rendered = Path(str(manifest.get("rendered_pdf") or ""))
        report_path = root / "qa" / "qa_report.json"
        valid_qa = False
        if rendered.is_file() and report_path.is_file():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
                valid_qa = (
                    not report.get("errors")
                    and report.get("source_sha256") == manifest.get("source_sha256")
                    and report.get("translated_sha256") == manifest.get("rendered_sha256")
                    and sha256_file(rendered) == manifest.get("rendered_sha256")
                )
            except (OSError, ValueError, TypeError):
                valid_qa = False
        if not valid_qa:
            # A copied qa_generated/accepted manifest may point at a report from
            # another job. Force real QA instead of accepting stale evidence.
            manifest["status"] = "rendered"
            manifest.pop("qa_report", None)
            changed = True
    if changed:
        write_json(manifest_path, manifest)


class PaperLocaleAdapter:
    name = "paperlocale"

    def run(self, source: Path, work_dir: Path, context: EngineContext,
            provider, checkpoint) -> RenderedOutputs:
        try:
            from paperlocale import preserved_workflow
            from paperlocale.domains import load_domain_pack
            from paperlocale.providers import TranslationContext
            from paperlocale.providers.base import Translation
            from paperlocale.workflow import initialize_run
        except ImportError as error:
            raise PaperLocaleEngineError("paperlocale_preflight_failed", str(error)) from error
        source = Path(source).resolve()
        work_dir = context.resolve(work_dir)
        input_sha = context.engine_input_sha256 or context.source_sha256
        if sha256_file(source) != input_sha:
            raise PaperLocaleEngineError("source_identity_changed", "Source SHA does not match job identity")
        domain = load_domain_pack(_prepare_domain(work_dir))
        root = work_dir / "paperlocale"
        root.mkdir(parents=True, exist_ok=True)
        if not (root / "run_manifest.json").exists():
            initialize_run(source_pdf=source, run_dir=root, source_language=context.language_in,
                           target_language=context.language_out)
        else:
            _rebind_resume_manifest(root, source, input_sha)
            _restore_upstream_inputs(root)
            _reconcile_resume_state(root)
            if not _callback_supported():
                raise PaperLocaleEngineError("vendor_checkpoint_patch_missing",
                                             "PaperLocale run_preserved lacks checkpoint_callback")

        def wrapped_provider():
            # Avoid importing the upstream Provider base at module import time:
            # API-only deployments do not install Engine A dependencies.
            from paperlocale.providers import TranslationProvider as UpstreamProvider

            class Adapter(UpstreamProvider):
                def __init__(self):
                    import threading
                    self._lock = threading.Lock()

                def translate(self, segments, upstream_context):
                    events = []
                    fields = getattr(TranslationContext, "__dataclass_fields__", None)
                    forwarded_context = {
                        name: getattr(upstream_context, name)
                        for name in fields if hasattr(upstream_context, name)
                    } if fields is not None else vars(upstream_context).copy()
                    forwarded_context.update(
                        source_language=context.language_in,
                        target_language=context.language_out,
                        domain=domain,
                    )
                    results = provider.translate(segments, TranslationContext(**forwarded_context))
                    normalized_targets = []
                    for segment, result in zip(segments, results):
                        src_text = str(getattr(segment, "text", "") or getattr(segment, "source", "") or "")
                        tgt_text = str(getattr(result, "target", "") or "")
                        if src_text.lstrip().startswith("• ") and tgt_text and not tgt_text.lstrip().startswith(("•", "●", "▪", "-", "·")):
                            tgt_text = "• " + tgt_text.lstrip()
                        normalized_targets.append(tgt_text)
                        provenance = dict(getattr(result, "provenance", None) or {})
                        provenance.setdefault("requested_model", "unrecorded")
                        provenance.setdefault("actual_model", None)
                        provenance.setdefault("route_reason", "provider")
                        if provenance["actual_model"] is None:
                            provenance["quality_flags"] = sorted(set(
                                list(provenance.get("quality_flags") or []) + ["model_unverified"]))
                        events.append({"segment_id": segment.id, **provenance})
                    with self._lock:
                        write_json(work_dir / "model-events" / f"{uuid.uuid4().hex}.json",
                                   {"events": events})
                    from ..providers.review_policy import (
                        run_semantic_review_batches,
                        semantic_review_mode,
                    )
                    if semantic_review_mode() != "off":
                        try:
                            from ..job_runner import JobRuntime
                            reviewer = JobRuntime._default_reviewer(None)
                        except Exception:
                            reviewer = None
                        if reviewer is not None and hasattr(reviewer, "review_semantic_batch"):
                            try:
                                if hasattr(reviewer, "__enter__"):
                                    reviewer.__enter__()
                                batch_items = [
                                    {
                                        "id": str(result.id),
                                        "source": str(getattr(segment, "text", "") or getattr(segment, "source", "") or ""),
                                        "target": tgt,
                                        "degraded": "model_degraded" in list((getattr(result, "provenance", None) or {}).get("quality_flags") or []),
                                    }
                                    for segment, result, tgt in zip(segments, results, normalized_targets)
                                    if tgt and len(str(getattr(segment, "text", "") or getattr(segment, "source", "") or "")) >= 20
                                ]
                                patched_map = run_semantic_review_batches(reviewer, batch_items)
                                if patched_map:
                                    normalized_targets = [
                                        patched_map.get(str(result.id), tgt)
                                        for result, tgt in zip(results, normalized_targets)
                                    ]
                            except Exception:
                                pass
                            finally:
                                if hasattr(reviewer, "__exit__"):
                                    try:
                                        reviewer.__exit__(None, None, None)
                                    except Exception:
                                        pass
                    return [Translation(result.id, tgt, getattr(result, "provenance", None))
                            for result, tgt in zip(results, normalized_targets)]

            return Adapter()

        font_policy = dict(context.font_policy)
        font_policy.setdefault("assets_root", str(Path(__file__).resolve().parents[3] / "assets" / "fonts"))
        from paperlocale.font_policy import FontPolicy

        policy = FontPolicy(Path(font_policy["assets_root"]))

        def run_preserved():
            return preserved_workflow.run_preserved(
                root,
                provider=wrapped_provider(),
                domain=domain,
                plan_path=None,
                font_file=context.font_policy.get("regular_font"),
                min_font_size=context.font_policy.get("min_font_size"),
                contract_repair=True,
                dpi=context.font_policy.get("dpi", 144),
                paragraph=True,
                generate_qa=True,
                font_policy=policy,
            )

        try:
            seen_rejection_states: set[tuple[tuple[str, str], ...]] = set()
            reviewed_refinement_ids: set[str] = set()
            result = None
            for _review_round in range(20):
                try:
                    result = run_preserved()
                    break
                except Exception as error:
                    rejected = getattr(error, "items", None)
                    if (
                        getattr(error, "category", None) != "translation"
                        or context.translation_reviewer is None
                        or not rejected
                    ):
                        raise
                    is_refinement_error = "自动版面精炼未通过科学内容校验" in str(error)
                    state_sig = tuple(sorted(
                        (str(item.get("id") or ""), str(item.get("target") or ""))
                        for item in rejected
                        if isinstance(item, dict)
                    ))
                    if state_sig in seen_rejection_states:
                        raise
                    seen_rejection_states.add(state_sig)
                    if is_refinement_error:
                        req_ids = {str(item["id"]) for item in rejected if isinstance(item, dict) and "id" in item}
                        if req_ids and req_ids.issubset(reviewed_refinement_ids):
                            raise
                        reviewed_refinement_ids.update(req_ids)
                    from paperlocale.contracts import (
                        read_jsonl,
                        validate_translation,
                        write_jsonl_atomic,
                    )
                    from paperlocale.pipeline import restored_content_errors

                    repair_context = json.loads(
                        (root / "repair_context.json").read_text(encoding="utf-8")
                    )
                    anchors = repair_context.get("anchors") or {}

                    reorder_kwargs = (
                        {"allow_reorder": True}
                        if "allow_reorder" in inspect.signature(restored_content_errors).parameters
                        else {}
                    )

                    segments_path = root / "segments.jsonl"
                    canonical_sources = {
                        str(item["id"]): str(item["source"])
                        for item in (read_jsonl(segments_path) if segments_path.exists() else [])
                        if isinstance(item, dict) and "id" in item and "source" in item
                    }
                    review_items = []
                    for item in rejected:
                        sid = str(item["id"])
                        canonical_source = (
                            item.get("validation_source")
                            or canonical_sources.get(sid)
                            or item["source"]
                        )
                        normalized_item = dict(item)
                        if normalized_item.get("source") != canonical_source:
                            normalized_item.setdefault("display_source", normalized_item.get("source"))
                            normalized_item["source"] = canonical_source
                        if sid in anchors and not normalized_item.get("anchors"):
                            normalized_item["anchors"] = dict(anchors[sid])
                        review_items.append(normalized_item)

                    def _canonical_source(row) -> str:
                        sid = str(row["id"])
                        return (
                            row.get("validation_source")
                            or canonical_sources.get(sid)
                            or row["source"]
                        )

                    def validate(row, target):
                        canonical_source = _canonical_source(row)
                        # Match the translation pipeline: a segment absent from
                        # repair_context has an empty anchor map, not no context.
                        row_anchors = anchors.get(row["id"], {})
                        return validate_translation(
                            canonical_source,
                            target,
                            domain,
                            anchor_text=row_anchors,
                        ) + restored_content_errors(
                            canonical_source, target, row_anchors, **reorder_kwargs
                        )

                    approved = context.translation_reviewer(review_items, validate)
                    if not approved:
                        raise
                    translations_path = root / "translations.jsonl"
                    existing = read_jsonl(translations_path) if translations_path.exists() else []
                    merged = {row["id"]: row for row in existing}
                    approved_ids: set[str] = set()
                    for row in approved:
                        if row["id"] not in {item["id"] for item in rejected}:
                            raise PaperLocaleEngineError(
                                "translation_review_identity_mismatch",
                                "Reviewer returned an unrequested segment",
                            )
                        if validate(row, row["target"]):
                            raise PaperLocaleEngineError(
                                "translation_review_validation_failed",
                                "Reviewer returned an invalid translation",
                            )
                        stored = dict(row)
                        stored["source"] = canonical_sources.get(str(row["id"]), _canonical_source(row))
                        if isinstance(stored.get("v5_provenance"), dict):
                            stored["v5_provenance"] = {
                                **stored["v5_provenance"],
                                "reviewed_target": stored["target"],
                            }
                        merged[row["id"]] = stored
                        approved_ids.add(str(row["id"]))
                    write_jsonl_atomic(root / "translation-review-inputs.jsonl", review_items)
                    write_jsonl_atomic(translations_path, list(merged.values()))
                    _prune_layout_refinements(root, segment_ids=approved_ids)
                    (root / "rejected_translations.jsonl").unlink(missing_ok=True)
            if result is None:
                raise PaperLocaleEngineError("translation_review_rounds_exhausted", "Exceeded translation review rounds")
        except PaperLocaleEngineError:
            raise
        except Exception as error:
            message = str(error)
            category = getattr(error, "category", None)
            error_type = type(error).__name__
            if any(code in message for code in FALLBACK_ERRORS):
                code = next(code for code in FALLBACK_ERRORS if code in message)
                raise PaperLocaleEngineError(code, message) from error
            # Explicit page-subset requests are never silently passed upstream.
            if "页码筛选" in message or "完整文档" in message:
                raise PaperLocaleEngineError("unsupported_page_subset", message) from error
            # PDF structural/preservation/font/layout limitations in PaperLocale
            # can safely fall back to Rust-core BabelDOC when engine='auto'.
            # Scientific/translation/model/identity errors never fall back.
            if (
                category == "preservation"
                or error_type == "PdfStreamError"
                or any(
                    marker in message
                    for marker in (
                        "保护区域像素发生变化",
                        "正文区域外像素改变",
                        "固定字形墨迹像素改变",
                        "正文字符没有安全删除范围",
                        "仍有未删除的待译原文",
                        "固定字符缺失或位置改变",
                        "Ambiguous original Form calls",
                        "Ambiguous original rectangle precision",
                        "图片与透明度蒙版尺寸不一致",
                        "链接发生变化",
                    )
                )
            ):
                raise PaperLocaleEngineError("paperlocale_preservation_failed", message) from error
            invalid_font_map = (
                isinstance(error, ValueError) and message == "invalid UTF-16 CMap destination"
            )
            if category == "source-glyph" or invalid_font_map or any(
                marker in message
                for marker in (
                    "行内字形尚不支持原字体重排",
                    "行内固定片段缺少可核验字形",
                )
            ):
                raise PaperLocaleEngineError("paperlocale_source_glyph_failed", message) from error
            if (
                category == "layout"
                or error_type == "DecompressionBombError"
                or any(
                    marker in message
                    for marker in (
                        "无法放入原区域",
                        "版面计划存在未解决诊断",
                        "逻辑分组必须覆盖每个正文块一次",
                        "OCR protected-only page lacks visible image evidence",
                        "OCR protected-only page contains painted source text",
                        "自动版面精炼未通过科学内容校验",
                        "疑似空白，非白像素比例=",
                    )
                )
            ):
                raise PaperLocaleEngineError("paperlocale_layout_failed", message) from error
            raise
        rendered = Path(str(result["rendered_pdf"]))
        if not rendered.is_file():
            raise PaperLocaleEngineError("render_missing", "PaperLocale produced no translated PDF")
        _copy_upstream_json(root)
        document = map_paperlocale(root, context.source_sha256,
                                   glossary_version=context.font_policy.get("glossary_version", ""),
                                   source_pages=int(result.get("source_pages") or 0) or None)
        events_by_id = {}
        for path in sorted((work_dir / "model-events").glob("*.json"), key=lambda p: p.stat().st_mtime):
            for event in read_jsonl(Path(path)) if path.suffix == ".jsonl" else json.loads(
                    path.read_text(encoding="utf-8")).get("events", []):
                if event.get("status") in {"miss", "failed", "unavailable"} or event.get("route_reason") == "tm_miss":
                    continue
                key = str(event["segment_id"])
                evidence = {name: event.get(name) for name in
                            ("actual_model", "requested_model", "route_reason", "quality_flags")}
                # Latest verified event wins across retries / tm_hit / transient 9B fallback
                prev = events_by_id.get(key)
                if prev is None or evidence.get("actual_model") or not prev.get("actual_model"):
                    events_by_id[key] = evidence
        for translation in document.translations:
            segment = next(row for row in document.segments
                           if row["occurrence_id"] == translation["occurrence_id"])
            evidence = events_by_id.get(segment["paperlocale_segment_id"])
            provenance = translation.get("v5_provenance") or {}
            reviewed_target = provenance.get("reviewed_target")
            if provenance.get("review_evidence") and (
                reviewed_target is None or translation.get("target") == reviewed_target
            ):
                translation["provider"] = "stepfun"
                translation["requested_model"] = provenance.get("requested_model")
                translation["actual_model"] = provenance.get("actual_model")
                translation["route_reason"] = provenance.get("route_reason", "stepfun_review")
                translation["quality_flags"] = sorted(
                    set(list(provenance.get("quality_flags") or []) + ["degraded_model"])
                )
                continue
            if evidence is None:
                flags = set(translation["quality_flags"]) | {"model_unverified"}
                translation["actual_model"] = None
                translation["quality_flags"] = sorted(flags)
                continue
            translation.update(evidence)
            translation["v5_provenance"] = evidence
            if evidence["actual_model"] is None:
                translation["quality_flags"] = sorted(set(
                    list(translation["quality_flags"]) + ["model_unverified"]))
        _archive_upstream_inputs(root)
        document.write(root)
        outputs = root / "outputs"
        outputs.mkdir(exist_ok=True)
        mono = outputs / "zh.pdf"
        shutil.copyfile(rendered, mono)
        dual = outputs / "bilingual.pdf"
        build_dual_pdf(source, mono, dual)
        report = json.loads((root / "qa-report.json").read_text(encoding="utf-8"))
        return RenderedOutputs(mono, dual, document, report, {"engine": self.name})

    def extract_ir(self, work_dir: Path, rendered: RenderedOutputs):
        if rendered.document is not None:
            rendered.document.validate()
            return rendered.document
        from ..ir import CanonicalDocument

        return CanonicalDocument.read(work_dir / "paperlocale")
