"""Credential-free, resumable execution of one translation job.

The container sees only ``/work`` and provider endpoints. It never imports or
opens the database, Zotero, or WebDAV clients. Durable checkpoints, not process
memory, decide whether OCR or translation work can be skipped.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .engines.base import EngineContext, RenderedOutputs
from .identity import v5_profile_hash
from .ir import (
    CanonicalDocument,
    resolve_artifact,
    sha256_file,
    write_json,
)

SHA256 = re.compile(r"^[0-9a-f]{64}$")
ENGINES = {"auto", "paperlocale", "babeldoc"}
MODEL_POLICIES = {"primary", "quality", "preview"}
REDO_MODES = {"redo-layout", "redo-translation"}
FALLBACK_ERRORS = frozenset({
    "unsupported_page_subset",
    "unsupported_rotated_page",
    "paperlocale_preflight_failed",
    "paperlocale_preservation_failed",
    "paperlocale_layout_failed",
    "paperlocale_source_glyph_failed",
})


class JobRunnerError(RuntimeError):
    pass


class CorruptReceipt(JobRunnerError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def _copy_fsynced(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = __import__("tempfile").mkstemp(prefix=f".{destination.name}.",
                                                           dir=destination.parent)
    try:
        with source.open("rb") as incoming, os.fdopen(descriptor, "wb") as outgoing:
            shutil.copyfileobj(incoming, outgoing)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        os.replace(temporary, destination)
        directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)



def restore_repeat_evidence(root: Path, saved: dict, segments: list[dict]) -> int:
    """Reattach only independently logged duplicate reviews to unchanged targets."""
    from .quality.scientific import check_scientific

    if saved.get("status") != "passed" or _json_sha(saved["translations"]) != saved.get(
        "translations_sha256"
    ):
        return 0
    by_id = {segment["occurrence_id"]: segment for segment in segments}
    originals = {}
    count = 0
    events = {r["occurrence_id"]: r for r in saved.get("responses", [])}
    if len(events) != len(saved.get("responses", [])):
        return 0
    for row in saved["translations"]:
        oid = row["occurrence_id"]
        segment = by_id.get(oid)
        event = events.get(oid)
        if not segment or not event or event.get("status") != "succeeded":
            continue
        if not SHA256.fullmatch(oid) or event.get("decision") != "accept":
            continue
        if not event.get("actual_model") or event.get("segment_id") != segment["segment_id"]:
            continue
        if row["segment_id"] != segment["segment_id"] or row["validation_status"] != "passed":
            continue
        log = root / "review-events" / f"{oid}.json"
        if not log.is_file() or log.is_symlink():
            continue
        receipt = json.loads(log.read_text())
        receipt.pop("schema_version", None)
        if receipt != event:
            continue
        provenance = row.get("v5_provenance") or {}
        key = (row["segment_id"], segment["source"], row["target"], provenance.get("target"))
        if provenance.get("review_evidence") == event and event.get("latency_ms", 0) > 0:
            originals[key] = event
            continue
        first = originals.get(key)
        if not first or row.get("actual_model") or event.get("latency_ms") != 0:
            continue
        if any(first.get(k) != event.get(k) for k in (
            "decision", "provider", "requested_model", "actual_model", "issues"
        )):
            continue
        if not provenance.get("target") or provenance.get("source") != segment["source"]:
            continue
        if provenance["target"] != row["target"]:
            continue
        if hashlib.sha256(row["target"].encode()).hexdigest() != row["translation_sha256"]:
            continue
        if check_scientific(segment["source"], row["target"],
                            protected=segment.get("protected_objects") or []).errors:
            continue
        row["v5_provenance"] = {**provenance, "review_evidence": event}
        count += 1
    return count


# Every module that decides what the ledger records and what the delivered PDFs
# contain. A render checkpoint is only replayable while these are unchanged.
_RENDER_FINGERPRINT_MODULES = (
    "paper_auto.engines.babeldoc",
    "paper_auto.engines.paperlocale",
    "paper_auto.engines.base",
    "paper_auto.postprocess.dual",
    "paper_auto.postprocess.links",
    "paper_auto.postprocess.rotated",
    "paper_auto.ir",
    "paper_auto.embedded_face",
    "paperlocale.paragraph_layout",
    "paperlocale.font_geometry",
    "paperlocale.font_policy",
    "paperlocale.contracts",
)


_CLASSIFIER_FINGERPRINT_MODULES = (
    "paper_auto.ocr.classifier",
)

_OCR_FINGERPRINT_MODULES = (
    "paper_auto.ocr.classifier",
    "paper_auto.ocr.gateway",
    "paper_auto.ocr.text_layer",
    "paper_auto.embedded_face",
)


def _code_fingerprint(modules: tuple[str, ...]) -> str:
    import importlib

    digest = hashlib.sha256()
    for name in modules:
        digest.update(name.encode("utf-8"))
        try:
            path = Path(getattr(importlib.import_module(name), "__file__", "") or "")
            digest.update(path.read_bytes() if path.is_file() else b"<missing>")
        except Exception:
            digest.update(b"<unavailable>")
    return digest.hexdigest()


def _render_code_fingerprint() -> str:
    """Digest the code that builds the ledger and the delivered PDFs.

    Replaying a render checkpoint written by different code would publish the
    old ledger next to a fixed engine, so an upgrade must invalidate the
    checkpoint instead of silently resuming from it.
    """
    return _code_fingerprint(_RENDER_FINGERPRINT_MODULES)


def _ocr_code_fingerprint() -> str:
    """Digest the OCR text-layer and CMap repair modules."""
    return _code_fingerprint(_OCR_FINGERPRINT_MODULES)


def _classifier_code_fingerprint() -> str:
    """Digest the OCR page classifier module."""
    return _code_fingerprint(_CLASSIFIER_FINGERPRINT_MODULES)


def _preserved_without_model(row: dict, segment: dict | None = None) -> bool:
    """True when the engine delivered this paragraph verbatim, without a model.

    Delegates to ``quality.gate.preserved_verbatim`` so the gate, reviewer
    runner, and lifecycle helper share one exact invariant.
    """
    from .quality.gate import preserved_verbatim

    return preserved_verbatim(segment, row)


def _matches_review_checkpoint(
    root: Path, saved: dict, segments: list[dict], translations: list[dict],
) -> bool:
    """Accept original inputs or their exactly reproducible evidence-only repair."""
    from copy import deepcopy

    digest = _json_sha(translations)
    if digest == saved.get("translations_sha256"):
        return True
    replay = deepcopy(saved)
    if not restore_repeat_evidence(root, replay, segments):
        return False
    return _json_sha(replay["translations"]) == digest


def validate_manifest(root: Path, manifest: Any) -> dict:
    """Validate immutable source identity and all container routing fields."""
    if not isinstance(manifest, dict) or manifest.get("schema_version") != "1.0":
        raise JobRunnerError("Invalid job manifest schema")
    job_id = manifest.get("job_id")
    if not isinstance(job_id, str) or not SHA256.fullmatch(job_id) or job_id != root.name:
        raise JobRunnerError("Job manifest/root identity mismatch")
    profile = manifest.get("profile_hash")
    if not isinstance(profile, str) or not SHA256.fullmatch(profile):
        raise JobRunnerError("Invalid job profile hash")
    engine = manifest.get("engine")
    if engine not in ENGINES or manifest.get("requested_engine", engine) not in ENGINES:
        raise JobRunnerError("Invalid job engine")
    policy = manifest.get("model_policy")
    if policy not in MODEL_POLICIES:
        raise JobRunnerError("Invalid model policy")
    if manifest.get("mode") not in {None, "translate", "redo-layout", "redo-translation", "preview"}:
        raise JobRunnerError("Invalid job mode")
    source_sha = manifest.get("source_sha256")
    if not isinstance(source_sha, str) or not SHA256.fullmatch(source_sha):
        raise JobRunnerError("Invalid source SHA")
    source = resolve_artifact(root, "source.pdf")
    if source.is_symlink() or not source.is_file() or sha256_file(source) != source_sha:
        raise JobRunnerError("source_sha_mismatch")
    outputs = manifest.get("outputs", ["mono", "dual"])
    if (not isinstance(outputs, list) or not outputs or len(outputs) != len(set(outputs))
            or set(outputs) - {"mono", "dual"}):
        raise JobRunnerError("Invalid requested outputs")
    manifest["outputs"] = outputs
    if "requested_engine" not in manifest:
        requested = engine
        if engine == "paperlocale" and manifest.get("mode") == "translate" and (
            profile == v5_profile_hash(source_sha, "translate", "auto", policy, outputs)
        ):
            requested = "auto"
        manifest["requested_engine"] = requested
    return manifest


def load_manifest(root: Path) -> dict:
    path = resolve_artifact(root, "manifest.json")
    if path.is_symlink() or not path.is_file():
        raise JobRunnerError("Job manifest is missing")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise JobRunnerError("Job manifest is unreadable") from error
    return validate_manifest(root, value)


class ReceiptHeartbeat:
    """Serialize running-receipt refreshes with terminal transitions."""

    def __init__(self, root: Path, job_id: str, attempt: int, *, interval: float = 15,
                 clock: Callable[[], None] | None = None):
        self.root, self.job_id, self.attempt = root, job_id, attempt
        self.interval = interval
        self.clock = clock or (lambda: threading.Event().wait(self.interval))
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.stage = "intake"
        self.progress = 0
        self.message = ""
        self.outputs: dict = {}
        self.model_events: list = []
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        from .queue import write_receipt

        with self._lock:
            write_receipt(self.root, self.job_id, self.attempt, self.stage, "running",
                          progress=self.progress, message=self.message,
                          outputs=self.outputs, model_events=self.model_events)

        def beat() -> None:
            while not self._stop.wait(self.interval):
                self.refresh()

        self.thread = threading.Thread(target=beat, name="job-receipt-heartbeat", daemon=True)
        self.thread.start()

    def update(self, stage: str, progress: int = 0, message: str = "") -> None:
        from .queue import write_receipt

        with self._lock:
            self.stage, self.progress, self.message = stage, progress, message
            write_receipt(self.root, self.job_id, self.attempt, stage, "running",
                          progress=progress, message=message, outputs=self.outputs,
                          model_events=self.model_events)

    def refresh(self) -> None:
        from .queue import write_receipt

        with self._lock:
            write_receipt(self.root, self.job_id, self.attempt, self.stage, "running",
                          progress=self.progress, message=self.message, outputs=self.outputs,
                          model_events=self.model_events)

    def finish(self, status: str, *, error: str = "", message: str = "",
               outputs: dict | None = None) -> dict:
        from .queue import write_receipt

        self._stop.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=max(1, self.interval * 2))
        with self._lock:
            self.outputs = outputs if outputs is not None else self.outputs
            return write_receipt(self.root, self.job_id, self.attempt, self.stage, status,
                                 progress=100 if status == "succeeded" else self.progress,
                                 message=message, error=error, outputs=self.outputs,
                                 model_events=self.model_events)


class Checkpoints:
    def __init__(self, runtime: "JobRuntime"):
        self.runtime = runtime

    def read(self, stage: str):
        from .queue import read_checkpoint

        return read_checkpoint(self.runtime.root, self.runtime.job_id, stage)

    def write(self, stage: str, payload: dict, **fields) -> dict:
        from .queue import write_checkpoint

        return write_checkpoint(self.runtime.root, self.runtime.job_id, stage, payload,
                                **fields)


class JobRuntime:
    def __init__(self, root: Path, *, attempt: int = 1, engines: dict | None = None,
                 provider_factory: Callable[[Path, EngineContext], Any] | None = None,
                 ocr_factory: Callable[..., Any] | None = None,
                 ocr_preparer: Callable[..., Any] | None = None,
                 evaluate: Callable[..., dict] | None = None,
                 reviewer_factory: Callable[["JobRuntime"], Any] | None = None,
                 memory_factory: Callable[["JobRuntime", EngineContext], Any] | None = None,
                 state_dir: Path | None = None,
                 heartbeat_interval: float = 15):
        self.root = Path(root)
        if type(attempt) is not int or attempt < 1:
            raise JobRunnerError("Invalid attempt")
        self.attempt = attempt
        from .engines.babeldoc import BabelDOCAdapter
        from .engines.paperlocale import PaperLocaleAdapter

        self.engines = engines or {"paperlocale": PaperLocaleAdapter(), "babeldoc": BabelDOCAdapter()}
        self.provider_factory = provider_factory
        self.ocr_factory = ocr_factory
        self.ocr_preparer = ocr_preparer
        self.evaluate = evaluate
        self.reviewer_factory = reviewer_factory
        self.memory_factory = memory_factory
        self.state_dir = Path(state_dir) if state_dir else None
        self.heartbeat_interval = heartbeat_interval
        self.job_id = self.root.name
        self.checkpoints = Checkpoints(self)
        self.heartbeat = ReceiptHeartbeat(self.root, self.job_id, attempt,
                                          interval=heartbeat_interval)
        self.cancelled = threading.Event()
        self.fallback_from: dict[str, str] | None = None
        self._review_lock = threading.Lock()

    def _verify_checkpoint(self, stage: str, input_sha: str | None = None,
                           artifact_sha: str | None = None) -> dict | None:
        value = self.checkpoints.read(stage)
        if value is None:
            return None
        if input_sha is not None and value["input_sha256"] != input_sha:
            raise JobRunnerError(f"{stage}_checkpoint_input_mismatch")
        if artifact_sha is not None and value["artifact_sha256"] != artifact_sha:
            raise JobRunnerError(f"{stage}_checkpoint_artifact_mismatch")
        return value

    def _discard_render_evidence(self) -> None:
        """Drop the render checkpoint and the review result it produced.

        Both describe the ledger that is about to be rebuilt, so replaying
        either one would publish a stale ledger or fail the review identity
        check. The engine reruns and the reviewer is asked again.
        """
        (self.root / "checkpoints" / "render.json").unlink(missing_ok=True)
        (self.root / "review-result.json").unlink(missing_ok=True)

    def _run_ocr(self, source_sha: str, *, source_pages: int) -> tuple[Path, dict]:
        from .ocr.classifier import classify_pages
        from .ocr.text_layer import source_pixels

        prepared_path = self.root / "prepared.pdf"
        receipt_path = self.root / "ocr.json"
        ocr_fingerprint = _ocr_code_fingerprint()
        classifier_fingerprint = _classifier_code_fingerprint()
        existing = self._verify_checkpoint("ocr", source_sha)
        if existing:
            if not prepared_path.is_file():
                raise JobRunnerError("ocr_checkpoint_artifact_mismatch")
            with __import__("pymupdf").open(prepared_path) as document:
                if len(document) != source_pages or existing["payload"].get("pages") != source_pages:
                    raise JobRunnerError("ocr_checkpoint_page_count_mismatch")
            prepared_sha = (existing.get("payload") or {}).get("prepared_sha256")
            if (prepared_path.is_file() and receipt_path.is_file()
                    and sha256_file(prepared_path) == prepared_sha):
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                if (receipt.get("source_sha256") == source_sha
                        and receipt.get("prepared_sha256") == prepared_sha):
                    # Rebuild prepared.pdf when OCR code changed on a document that
                    # needed OCR/CMap work, or when the classifier itself changed.
                    needed_ocr = any(
                        p.get("classification") in {"ocr", "review"}
                        for p in (receipt.get("pages") or [])
                    )
                    payload = existing.get("payload") or {}
                    saved_fp = payload.get("code_fingerprint")
                    saved_cls_fp = payload.get("classifier_fingerprint")
                    classifier_changed = (
                        saved_cls_fp is not None and saved_cls_fp != classifier_fingerprint
                    )
                    if (not needed_ocr and not classifier_changed) or (
                        needed_ocr and saved_fp == ocr_fingerprint
                    ):
                        return prepared_path, receipt
                    (self.root / "checkpoints" / "ocr.json").unlink(missing_ok=True)
                    (self.root / "checkpoints" / "translate.json").unlink(missing_ok=True)
                    prepared_path.unlink(missing_ok=True)
                    receipt_path.unlink(missing_ok=True)
                    stamp = time.time_ns()
                    for stale_name in ("paperlocale", "babeldoc-work"):
                        stale_dir = self.root / stale_name
                        if stale_dir.exists():
                            os.replace(stale_dir, self.root / f"{stale_name}.stale-{stamp}")
                    self._discard_render_evidence()
                else:
                    raise JobRunnerError("ocr_checkpoint_artifact_mismatch")
            else:
                raise JobRunnerError("ocr_checkpoint_artifact_mismatch")
        # A crash after the atomic OCR files but before checkpoint adoption must
        # not submit another billable OCR request.
        if prepared_path.is_file() and receipt_path.is_file():
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (ValueError, UnicodeDecodeError) as error:
                raise JobRunnerError("ocr_receipt_unreadable") from error
            if (receipt.get("source_sha256") == source_sha
                    and receipt.get("prepared_sha256") == sha256_file(prepared_path)):
                with __import__("pymupdf").open(prepared_path) as document:
                    if len(document) != source_pages:
                        raise JobRunnerError("prepared_page_count_mismatch")
                return prepared_path, receipt
            raise JobRunnerError("ocr_artifact_mismatch")
        source = self.root / "source.pdf"
        if prepared_path.exists():
            preserved = self.root / f"prepared.invalid-{time.time_ns()}.pdf"
            os.replace(prepared_path, preserved)
        classes = classify_pages(source)
        selected = [row.page for row in classes if row.kind in {"ocr", "review"}]
        expected_pages = len(classes)
        if expected_pages != source_pages:
            raise JobRunnerError("source_page_count_changed")
        if self.ocr_preparer:
            gateway = self._ocr_gateway() if selected and self.ocr_factory is None else None
            prepared, receipt = self.ocr_preparer(source, self.root, gateway)
        elif selected:
            from .ocr.text_layer import build_prepared_pdf

            gateway = self._ocr_gateway()
            prepared, receipt = build_prepared_pdf(
                self.root / "source.pdf", self.root, gateway,
                preferred_model=getattr(gateway, "preferred_model", None),
            )
        else:
            _copy_fsynced(source, prepared_path)
            receipt = {
                "source_sha256": source_sha,
                "pages": [{"page": row.page, "classification": row.kind,
                           "printable_characters": row.printable_characters,
                           "replacement_characters": row.replacement_characters} for row in classes],
                "requested_layout_model": None, "provider_model_evidence": None,
                "actual_model": None, "evidence": "not_requested", "provider_job_ids": [],
                "recognized_characters": 0, "prepared_sha256": sha256_file(prepared_path),
                "fallback_reason": None,
            }
            write_json(receipt_path, receipt)
        if receipt.get("prepared_sha256") != sha256_file(prepared_path):
            raise JobRunnerError("ocr_artifact_mismatch")
        with __import__("pymupdf").open(prepared_path) as document:
            if len(document) != expected_pages:
                raise JobRunnerError("prepared_page_count_mismatch")
            if selected:
                text = "".join(page.get_text() for page in document)
                if "\ufffd" in text or "\x00" in text:
                    raise JobRunnerError("prepared_text_cmap_invalid")
                repaired_pages = {
                    page for repair in receipt.get("cmap_repairs", [])
                    for page in repair.get("pages", [])
                }
                native_pages = {row.page for row in classes if row.kind == "native"} - repaired_pages
                with __import__("pymupdf").open(self.root / "source.pdf") as original:
                    for number in native_pages:
                        original_text = "".join(document[number - 1].get_text().split())
                        expected_text = "".join(original[number - 1].get_text().split())
                        if original_text != expected_text:
                            raise JobRunnerError("prepared_native_text_changed")
                    for number in repaired_pages & {row.page for row in classes}:
                        if source_pixels(original[number - 1]) != source_pixels(document[number - 1]):
                            raise JobRunnerError("prepared_native_pixels_changed")
        self.checkpoints.write("ocr", {"prepared_sha256": receipt["prepared_sha256"],
                                      "ocr_sha256": sha256_file(receipt_path),
                                      "pages": expected_pages,
                                      "code_fingerprint": ocr_fingerprint,
                                      "classifier_fingerprint": classifier_fingerprint},
                               input_sha256=source_sha,
                               artifact_sha256=receipt["prepared_sha256"])
        return prepared_path, receipt

    def _ocr_gateway(self):
        if self.ocr_factory:
            return self.ocr_factory(self)
        from .ocr.gateway import OCRGateway

        url = os.environ.get("PAPER_AUTO_OCR_GATEWAY_URL", "")
        token_file = os.environ.get("PAPER_AUTO_OCR_GATEWAY_TOKEN_FILE")
        if not url or not token_file:
            raise JobRunnerError("ocr_gateway_not_configured")
        return OCRGateway.from_files(url, Path(token_file))

    def _provider(self, context: EngineContext):
        factory = self.provider_factory or self._default_provider
        provider = factory(self, context)
        if hasattr(provider, "__enter__"):
            provider.__enter__()
        return provider

    @staticmethod
    def _default_provider(runtime: "JobRuntime", context: EngineContext):
        from .providers.index import IndexModelPolicy, IndexProvider

        policy_value = runtime.manifest.get("index_policy")
        if policy_value is None:
            raise JobRunnerError("translation_provider_not_configured")
        bridge_url = os.environ.get("PAPER_AUTO_INDEX_BRIDGE_URL", "")
        if not bridge_url:
            raise JobRunnerError("index_bridge_not_configured")
        provider = IndexProvider(
            bridge_url, IndexModelPolicy.model_validate(policy_value), work_dir=runtime.root,
            read_timeout=float(os.environ["PAPER_AUTO_INDEX_READ_TIMEOUT"])
            if "PAPER_AUTO_INDEX_READ_TIMEOUT" in os.environ else 120,
            max_workers=int(os.environ["PAPER_AUTO_INDEX_WORKERS"])
            if "PAPER_AUTO_INDEX_WORKERS" in os.environ else 16,
        )
        if runtime.manifest.get("mode") in REDO_MODES:
            return provider
        return provider if any((runtime.root / name).is_file() for name in
                               ("translations.jsonl", "review-result.json")) else (
            runtime._memory_provider(provider, context, mode=context.model_policy))

    def _memory_provider(self, provider, context: EngineContext, *, mode: str | None = None):
        from .providers.index import IndexModelPolicy
        from .providers.memory import MemoryContext, TranslationMemory, TranslationMemoryProvider

        policy = getattr(provider, "policy", None)
        if policy is None and self.manifest.get("index_policy"):
            policy = IndexModelPolicy.model_validate(self.manifest["index_policy"])
        memory = (self.memory_factory(self, context) if self.memory_factory else
                  TranslationMemory(self.root / "tm"))
        glossary_path = self.root / "glossary.json"
        domain = ""
        if (self.root / "segments.jsonl").is_file():
            document = CanonicalDocument.read(self.root, context.source_sha256)
            domain = document.metadata.get("domain_sha256") or document.glossary_version or ""
        if glossary_path.is_file():
            domain = json.loads(glossary_path.read_text(encoding="utf-8"))[
                "content_sha256"] or domain
        return TranslationMemoryProvider(
            provider, memory,
            MemoryContext(context.source_sha256, context.language_in, context.language_out, domain),
            policy=policy, mode=mode or context.model_policy, work_dir=self.root,
        )

    def _close(self, resource: Any) -> None:
        if resource is None:
            return
        try:
            if hasattr(resource, "close"):
                resource.close()
            elif hasattr(resource, "__exit__"):
                resource.__exit__(None, None, None)
        finally:
            if hasattr(resource, "client") and getattr(resource, "owns_client", False):
                resource.client.close()

    def _redo_reference(self, original: dict) -> tuple[Path, dict]:
        reference = original.get("redo_reference")
        if not isinstance(reference, dict):
            raise JobRunnerError("redo_reference_missing")
        job_id = reference.get("job_id")
        run_dir = reference.get("run_dir")
        if not isinstance(job_id, str) or not SHA256.fullmatch(job_id):
            raise JobRunnerError("redo_reference_invalid")
        if not isinstance(run_dir, str) or not Path(run_dir).is_absolute():
            raise JobRunnerError("redo_reference_invalid")
        base = (self.state_dir or self.root.parent.parent).resolve()
        path = Path(run_dir).resolve()
        jobs = (base / "jobs").resolve() if self.state_dir else base
        if (self.state_dir and not path.is_relative_to(jobs)) or (
                not self.state_dir and not path.is_relative_to(base)) or path.name != job_id:
            raise JobRunnerError("redo_reference_outside_state")
        for relative in ("source.pdf", "segments.jsonl", "translations.jsonl"):
            if resolve_artifact(path, relative).is_symlink():
                raise JobRunnerError("redo_reference_symlink")
        if sha256_file(path / "source.pdf") != original["source_sha256"]:
            raise JobRunnerError("redo_reference_source_mismatch")
        previous_manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        if previous_manifest.get("source_sha256") != original["source_sha256"]:
            raise JobRunnerError("redo_reference_source_mismatch")
        previous = CanonicalDocument.read(path, original["source_sha256"])
        return path, {"document": previous, "job_id": job_id, "run_dir": run_dir}

    def _persist_tm(self, document: CanonicalDocument, context: EngineContext) -> None:
        from .providers.lifecycle import memory_domain_sha
        from .providers.memory import MemoryContext, TranslationMemory

        memory = (self.memory_factory(self, context) if self.memory_factory else
                  TranslationMemory(self.root / "tm"))
        memory.upsert(MemoryContext(context.source_sha256, context.language_in,
                                    context.language_out, memory_domain_sha(document)),
                      document.translations)

    def _review_translation_rejections(
        self, rows: list[dict], validator: Callable[[dict, str], list[str]]
    ) -> list[dict]:
        from .providers.index import ReviewBudget, ReviewRequest

        if not rows:
            return []
        with self._review_lock:
            return self._review_translation_rejections_locked(rows, validator)

    def _review_translation_rejections_locked(
        self, rows: list[dict], validator: Callable[[dict, str], list[str]]
    ) -> list[dict]:
        from .providers.index import ReviewBudget, ReviewRequest

        review_path = self.root / "translation-review.json"
        saved = (
            json.loads(review_path.read_text(encoding="utf-8"))
            if review_path.is_file()
            else {
                "schema_version": "1.0",
                "segments": {},
            }
        )
        records = saved.setdefault("segments", {})
        approved_by_id = {}
        pending = []
        for row in rows:
            key = hashlib.sha256(
                _json_sha(
                    {
                        "id": row["id"],
                        "source": row["source"],
                        "errors": list(row.get("errors") or []),
                    }
                ).encode()
            ).hexdigest()
            record = records.get(key)
            if record is not None:
                approved = record["translation"]
                if approved["id"] != row["id"] or approved["source"] != row["source"]:
                    raise JobRunnerError("translation_review_checkpoint_identity_mismatch")
                if validator(row, approved["target"]):
                    raise JobRunnerError("translation_review_checkpoint_validation_failed")
                approved_by_id[row["id"]] = approved
            else:
                pending.append((key, row))
        if not pending:
            return [approved_by_id[row["id"]] for row in rows]
        persisted_ids: set[str] = set()
        persisted_characters = 0
        for rec in records.values():
            if isinstance(rec, dict) and isinstance(rec.get("translation"), dict):
                tr = rec["translation"]
                if tr.get("id"):
                    persisted_ids.add(str(tr["id"]))
                persisted_characters += len(str(tr.get("source") or ""))
        pending_ids = {str(row["id"]) for _, row in pending}
        re_reviewed_overlap = persisted_ids & pending_ids
        max_segments = int(os.environ.get("PAPER_AUTO_REVIEW_MAX_SEGMENTS", "200"))
        budget = ReviewBudget(
            maximum_segments=max(0, max_segments - len(re_reviewed_overlap)),
            maximum_characters=int(os.environ.get("PAPER_AUTO_REVIEW_MAX_CHARACTERS", "120000")),
            reviewed=(persisted_ids - pending_ids) | {str(row["id"]) for row in approved_by_id.values()},
            characters=persisted_characters,
        )
        factory = self.reviewer_factory or self._default_reviewer
        try:
            reviewer = factory(self)
        except (OSError, ValueError) as error:
            raise JobRunnerError("translation_reviewer_not_configured") from error
        if reviewer is None:
            if len(approved_by_id) != len(rows):
                raise JobRunnerError("translation_reviewer_not_configured")
            return [approved_by_id[row["id"]] for row in rows]
        try:
            if hasattr(reviewer, "__enter__"):
                reviewer.__enter__()
            from concurrent.futures import ThreadPoolExecutor

            max_review_workers = max(1, int(os.environ.get("PAPER_AUTO_REVIEW_WORKERS", "6")))
            prefetched_rej: dict[str, tuple[object | None, Exception | None]] = {}
            if len(pending) > 1 and max_review_workers > 1:
                admittable = []
                sim_reviewed = set(budget.reviewed)
                sim_chars = budget.characters
                for key, row in pending:
                    req = ReviewRequest(
                        row["id"], row["source"], row["target"], list(row.get("errors") or []),
                        dict(row.get("anchors") or {}),
                    )
                    if req.segment_id in sim_reviewed:
                        break
                    if (len(sim_reviewed) >= budget.maximum_segments
                            or sim_chars + len(req.source) > budget.maximum_characters):
                        break
                    sim_reviewed.add(req.segment_id)
                    sim_chars += len(req.source)
                    admittable.append((key, row, req))
                if len(admittable) > 1:
                    def _run_rej(item):
                        _k, r, rq = item
                        rb = ReviewBudget(maximum_segments=1,
                                          maximum_characters=max(budget.maximum_characters, len(rq.source)),
                                          reviewed=set())
                        try:
                            return reviewer.review_or_block(
                                rq, rb, lambda target, row=r: validator(row, target)
                            ), None
                        except Exception as exc:
                            return None, exc

                    with ThreadPoolExecutor(max_workers=min(max_review_workers, len(admittable))) as pool:
                        futs = {k: pool.submit(_run_rej, (k, r, rq)) for k, r, rq in admittable}
                        for k, fut in futs.items():
                            prefetched_rej[k] = fut.result()

            for key, row in pending:
                request = ReviewRequest(
                    row["id"], row["source"], row["target"], list(row.get("errors") or []),
                    dict(row.get("anchors") or {}),
                )
                try:
                    if key in prefetched_rej:
                        budget.admit(request)
                        pref_res, pref_err = prefetched_rej[key]
                        if pref_err is not None:
                            raise pref_err
                        response = pref_res
                    else:
                        response = reviewer.review_or_block(
                            request,
                            budget,
                            lambda target, row=row: validator(row, target),
                        )
                except Exception as error:
                    write_json(
                        self.root / "translation-review-failures" / f"{key}.json",
                        {
                            "schema_version": "1.0",
                            "segment_id": request.segment_id,
                            "source": request.source,
                            "target": request.target,
                            "errors": request.errors,
                            "failure": str(error),
                            "review_target": getattr(error, "review_target", None),
                            "review_errors": getattr(error, "review_errors", []),
                            "anchors": request.anchors or {},
                            **({"normalization": error.normalization}
                               if getattr(error, "normalization", None) is not None else {}),
                            "failed_at": __import__("datetime").datetime.now(
                                __import__("datetime").timezone.utc).isoformat(),
                        },
                    )
                    raise
                if not response.actual_model:
                    raise JobRunnerError("translation_review_model_unverified")
                evidence = {
                    "segment_id": response.segment_id,
                    "provider": "stepfun",
                    "occurrence_id": row["id"],
                    "requested_model": reviewer.model,
                    "actual_model": response.actual_model,
                    "decision": response.decision,
                    "issues": response.issues,
                    "latency_ms": response.latency_ms,
                    "status": "succeeded",
                    **({"normalization": response.normalization}
                       if response.normalization is not None else {}),
                }
                approved = {
                    **row,
                    "target": response.target,
                    "errors": [],
                    "v5_provenance": {
                        **dict(row.get("v5_provenance") or {}),
                        "requested_model": reviewer.model,
                        "actual_model": response.actual_model,
                        "route_reason": "stepfun_" + response.decision,
                        "quality_flags": sorted(
                            set(
                                list((row.get("v5_provenance") or {}).get("quality_flags") or [])
                                + ["degraded_model"]
                            )
                        ),
                        "review_evidence": evidence,
                    },
                }
                if validator(row, approved["target"]):
                    raise JobRunnerError("translation_review_validation_failed")
                records[key] = {"translation": approved}
                write_json(review_path, saved)
                write_json(
                    self.root / "translation-review-events" / f"{row['id']}.json",
                    {"schema_version": "1.0", **evidence},
                )
                approved_by_id[row["id"]] = approved
            return [approved_by_id[row["id"]] for row in rows]
        finally:
            self._close(reviewer)

    def _review(self, document: CanonicalDocument, context: EngineContext) -> CanonicalDocument:
        from .providers.index import ReviewBudget
        from .providers.lifecycle import review_flagged
        from .quality.gate import has_valid_review_evidence
        from .quality.scientific import check_scientific

        by_occ = {row["occurrence_id"]: row for row in document.segments}
        flagged = [row for row in document.translations
                   if (row.get("quality_flags") or row.get("validation_status") in {"failed", "manual_review"})
                   and not has_valid_review_evidence(row)
                   and not _preserved_without_model(row, by_occ.get(row.get("occurrence_id")))]
        result_path = self.root / "review-result.json"
        if result_path.is_file():
            saved = json.loads(result_path.read_text(encoding="utf-8"))
            if not _matches_review_checkpoint(
                self.root, saved, document.segments, document.translations
            ):
                raise JobRunnerError("review_checkpoint_input_mismatch")
            segments = {row["occurrence_id"]: row for row in document.segments}
            for row in saved["translations"]:
                evidence = (row.get("v5_provenance") or {}).get("review_evidence")
                if isinstance(evidence, dict):
                    segment = segments.get(row["occurrence_id"], {})
                    bound = {
                        row["occurrence_id"],
                        segment.get("segment_id"),
                        segment.get("paperlocale_segment_id"),
                    }
                    identity = evidence.get("occurrence_id")
                    if identity is not None and identity not in bound:
                        raise JobRunnerError("review_checkpoint_occurrence_mismatch")
            restore_repeat_evidence(self.root, saved, document.segments)
            document.translations = saved["translations"]
            document.validate()
            return document
        if not flagged:
            write_json(result_path, {"schema_version": "1.0", "status": "passed",
                                     "translations_sha256": _json_sha(document.translations),
                                     "translations": document.translations, "responses": []})
            return document
        factory = self.reviewer_factory or self._default_reviewer
        try:
            reviewer = factory(self)
        except (OSError, ValueError) as error:
            raise JobRunnerError("reviewer_not_configured") from error
        if reviewer is None:
            for row in document.translations:
                if (not has_valid_review_evidence(row)
                        and not _preserved_without_model(row, by_occ.get(row.get("occurrence_id")))
                        and (row.get("quality_flags") or row.get("validation_status") in {"failed", "manual_review"})):
                    row["validation_status"] = "manual_review"
                    row["quality_flags"] = sorted(set(
                        list(row.get("quality_flags") or []) + ["manual_review"]))
            document.validate()
            write_json(result_path, {"schema_version": "1.0", "status": "manual_review",
                                     "reason": "reviewer_not_configured",
                                     "translations_sha256": _json_sha(document.translations),
                                     "translations": document.translations, "responses": []})
            return document
        try:
            if hasattr(reviewer, "__enter__"):
                reviewer.__enter__()

            def validator(target, source):
                return check_scientific(source, target, protected=[]).errors

            def emit(_stage, evidence):
                write_json(self.root / "review-events" / f"{evidence['occurrence_id']}.json",
                           {"schema_version": "1.0", **evidence})

            outcome = review_flagged(
                document.translations, document.segments, reviewer, validator,
                budget=ReviewBudget(), emit=emit,
            )
            document.translations = list(outcome.translations)
            document.validate()
            write_json(result_path, {"schema_version": "1.0", "status": outcome.status,
                                     "translations_sha256": _json_sha(document.translations),
                                     "translations": document.translations,
                                     "responses": list(outcome.responses),
                                     "budget": {"segments": len(outcome.budget.reviewed),
                                                "characters": outcome.budget.characters}})
            return document
        finally:
            self._close(reviewer)

    @staticmethod
    def _default_reviewer(runtime: "JobRuntime"):
        from .providers.stepfun import StepFunReviewer

        base_url = os.environ.get("PAPER_AUTO_STEPFUN_BASE_URL", "").strip()
        key_file = os.environ.get("PAPER_AUTO_STEPFUN_KEY_FILE", "").strip()
        api_key = os.environ.get("PAPER_AUTO_STEPFUN_API_KEY", "").strip()
        if not base_url or (not key_file and not api_key):
            return None
        options = {}
        model = os.environ.get("PAPER_AUTO_STEPFUN_MODEL", "").strip()
        if model:
            options["model"] = model
        timeout = os.environ.get("PAPER_AUTO_STEPFUN_TIMEOUT_SECONDS", "").strip()
        if timeout:
            options["timeout_seconds"] = float(timeout)
        extra_raw = os.environ.get("PAPER_AUTO_STEPFUN_EXTRA_BODY_JSON", "").strip()
        if extra_raw:
            options["extra_body"] = json.loads(extra_raw)
        fallback_base_url = os.environ.get("PAPER_AUTO_STEPFUN_FALLBACK_BASE_URL", "").strip()
        fallback_key_file = os.environ.get("PAPER_AUTO_STEPFUN_FALLBACK_KEY_FILE", "").strip()
        fallback_api_key = os.environ.get("PAPER_AUTO_STEPFUN_FALLBACK_API_KEY", "").strip()
        if fallback_base_url or fallback_key_file or fallback_api_key:
            if not fallback_base_url or (not fallback_key_file and not fallback_api_key):
                raise ValueError(
                    "both PAPER_AUTO_STEPFUN_FALLBACK_BASE_URL and "
                    "PAPER_AUTO_STEPFUN_FALLBACK_KEY_FILE (or PAPER_AUTO_STEPFUN_FALLBACK_API_KEY) are required"
                )
            options["fallback_base_url"] = fallback_base_url
            if key_file:
                if fallback_key_file:
                    options["fallback_key_file"] = fallback_key_file
                else:
                    options["fallback_api_key"] = fallback_api_key
            else:
                options["fallback_api_key"] = (
                    Path(fallback_key_file).read_text(encoding="utf-8").strip()
                    if fallback_key_file else fallback_api_key
                )
            fallback_model = os.environ.get("PAPER_AUTO_STEPFUN_FALLBACK_MODEL", "").strip()
            if fallback_model:
                options["fallback_model"] = fallback_model
            fallback_timeout = os.environ.get(
                "PAPER_AUTO_STEPFUN_FALLBACK_TIMEOUT_SECONDS", ""
            ).strip()
            if fallback_timeout:
                options["fallback_timeout_seconds"] = float(fallback_timeout)
            fallback_extra_raw = os.environ.get(
                "PAPER_AUTO_STEPFUN_FALLBACK_EXTRA_BODY_JSON", ""
            ).strip()
            if fallback_extra_raw:
                options["fallback_extra_body"] = json.loads(fallback_extra_raw)
        if key_file:
            return StepFunReviewer.from_files(base_url, Path(key_file), **options)
        return StepFunReviewer(base_url, api_key, **options)

    def _engine(self, name: str, context: EngineContext, source: Path):
        from .providers.index import PolicyError, Translation

        mode = self.manifest.get("mode")
        provider = None if mode == "redo-layout" else self._provider(context)
        previous = self._redo_reference(self.manifest)[1]["document"] if mode in REDO_MODES else None
        if mode == "redo-layout":
            passed = [row for row in previous.translations if row["validation_status"] == "passed"]

            class RelayoutProvider:
                def translate(self, segments, _context):
                    by_id = {}
                    for row in passed:
                        old = by_id.setdefault(row["segment_id"], row)
                        if old["target"] != row["target"]:
                            raise PolicyError("redo_layout_conflicting_translation")
                    results = []
                    for segment in segments:
                        row = by_id.get(segment.id)
                        if row is None:
                            raise PolicyError("redo_layout_translation_not_passed")
                        results.append(Translation(segment.id, row["target"], {
                            **row, "route_reason": "redo_layout_translation_reused",
                        }))
                    return results

            provider = RelayoutProvider()
        elif mode == "redo-translation" and not (self.root / "translations.jsonl").exists():
            from .providers.index import IndexModelPolicy
            from .providers.lifecycle import prepare_redo_translation
            from .providers.memory import TranslationMemory, TranslationMemoryProvider

            policy = IndexModelPolicy.model_validate(self.manifest["index_policy"])
            memory = (self.memory_factory(self, context) if self.memory_factory else
                      TranslationMemory(self.root / "tm"))
            prepare_redo_translation(previous, memory, policy=policy, mode=context.model_policy)
            if not isinstance(provider, TranslationMemoryProvider):
                provider = self._memory_provider(provider, context, mode="redo-translation")
        engine = self.engines.get(name)
        if engine is None:
            self._close(provider)
            raise JobRunnerError(f"engine_unavailable:{name}")
        return provider, engine.run(source, self.root, context, provider, self.checkpoints)

    def _fallback(self, error: Exception, context: EngineContext, source: Path) -> RenderedOutputs:
        # Match explicit error codes, never a translated paragraph's prose.
        code = getattr(error, "code", None)
        if code not in FALLBACK_ERRORS:
            raise error
        self.fallback_from = {
            "engine": "paperlocale",
            "reason": code,
            "detail": str(error)[:500],
            "code_fingerprint": _render_code_fingerprint(),
        }
        # Harvest passed pure-text PaperLocale translations into job TM before archiving
        # model-events so BabelDOC does not pay 2x API calls and latency on fallback.
        seeded_tm = self._harvest_fallback_tm(context)
        # Archive any partial PaperLocale model-events so Engine B starts cleanly.
        events_dir = self.root / "model-events"
        if events_dir.is_dir():
            archive_dir = self.root / "paperlocale" / "model-events-archive"
            archive_dir.mkdir(parents=True, exist_ok=True)
            for item in sorted(events_dir.glob("*.json")):
                shutil.move(str(item), str(archive_dir / item.name))
        self.heartbeat.update("intake", message=f"engine_fallback:{code}")
        provider = self._provider(context)
        if seeded_tm > 0:
            from .providers.memory import TranslationMemoryProvider
            if not isinstance(provider, TranslationMemoryProvider):
                provider = self._memory_provider(provider, context, mode=context.model_policy)
        try:
            return self.engines["babeldoc"].run(source, self.root, context, provider,
                                                self.checkpoints)
        finally:
            self._close(provider)

    def _ensure_paper_glossary(self, prepared_pdf: Path) -> None:
        glossary_cache = self.root / "paper-glossary.json"
        if glossary_cache.is_file():
            return
        if os.environ.get("PAPER_AUTO_PRE_GLOSSARY", "1").strip().lower() in {"0", "false", "no", "off"}:
            return
        try:
            factory = self.reviewer_factory or self._default_reviewer
            reviewer = factory(self)
        except Exception:
            return
        if reviewer is None or not hasattr(reviewer, "extract_glossary"):
            return
        from .providers.review_policy import extract_paper_glossary
        try:
            if hasattr(reviewer, "__enter__"):
                reviewer.__enter__()
            terms = extract_paper_glossary(prepared_pdf, reviewer)
        except Exception:
            terms = {}
        finally:
            if hasattr(reviewer, "__exit__"):
                try:
                    reviewer.__exit__(None, None, None)
                except Exception:
                    pass
        write_json(glossary_cache, {"schema_version": "1.0", "terms": terms})

    def _harvest_fallback_tm(self, context: EngineContext) -> int:
        events_dir = self.root / "model-events"
        if not events_dir.is_dir():
            return 0
        from .ir import segment_id as ir_segment_id
        from .providers.memory import MemoryContext, TranslationMemory

        marker_re = re.compile(r"\{v\d+\}")
        entries_by_id: dict[str, dict] = {}
        for item in sorted(events_dir.glob("*.json")):
            if item.is_symlink() or not item.is_file():
                continue
            try:
                event = json.loads(item.read_text(encoding="utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            if event.get("status") not in (None, "succeeded", "passed"):
                continue
            source_text = event.get("source")
            target_text = event.get("target")
            actual_model = event.get("actual_model")
            if (
                not isinstance(source_text, str)
                or not isinstance(target_text, str)
                or not source_text.strip()
                or not target_text.strip()
                or not actual_model
                or marker_re.search(source_text)
                or marker_re.search(target_text)
            ):
                continue
            flags = list(event.get("quality_flags") or [])
            if any(f in flags for f in ("model_degraded", "model_unverified", "manual_review")):
                continue
            sid = ir_segment_id(source_text)
            entries_by_id[sid] = {
                "segment_id": sid,
                "target": target_text,
                "translation_sha256": hashlib.sha256(target_text.encode("utf-8")).hexdigest(),
                "provider": str(event.get("provider") or "index"),
                "actual_model": str(actual_model),
                "route_reason": str(event.get("route_reason") or "preferred"),
                "validation_status": "passed",
                "quality_flags": [],
                "v5_provenance": {
                    "source": "paperlocale_fallback_tm",
                    "actual_model": str(actual_model),
                },
            }
        if not entries_by_id:
            return 0
        try:
            memory = (self.memory_factory(self, context) if self.memory_factory else
                      TranslationMemory(self.root / "tm"))
            glossary_path = self.root / "glossary.json"
            domain = ""
            if glossary_path.is_file():
                domain = json.loads(glossary_path.read_text(encoding="utf-8")).get("content_sha256") or ""
            mem_ctx = MemoryContext(
                context.source_sha256, context.language_in, context.language_out, domain
            )
            memory.upsert(mem_ctx, entries_by_id.values())
            return len(entries_by_id)
        except Exception:
            return 0

    def _model_events(self) -> list[dict]:
        rows = []
        for path in sorted((self.root / "model-events").glob("*.json")):
            if path.is_symlink() or not path.is_file():
                raise JobRunnerError("invalid_model_event")
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, UnicodeDecodeError) as error:
                raise JobRunnerError("corrupt_model_event") from error
            if not isinstance(value, dict):
                raise JobRunnerError("invalid_model_event")
            rows.append(value)
        return rows

    def _translation_checkpoint(self, document: CanonicalDocument) -> dict:
        events = self._model_events()
        artifact = _json_sha({"translations": document.translations, "model_events": events})
        payload = {"segment_ids": [row["segment_id"] for row in document.segments],
                   "translation_sha256": artifact, "model_events": len(events)}
        self.checkpoints.write("translate", payload, input_sha256=document.document_sha256,
                               artifact_sha256=artifact)
        return payload

    def _manifest(self, original: dict, *, prepared: Path, ocr: dict,
                  engine_name: str, context: EngineContext) -> dict:
        preserved = []
        for candidate in (self.root / "native-ir" / "preservation_report.json",):
            if candidate.is_file():
                value = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(value, dict):
                    preserved.extend(value.get("preserved_blocks") or [])
        manifest = dict(original)
        manifest.update({
            "schema_version": "1.0", "job_id": self.job_id,
            "source_pages": int(manifest.get("source_pages") or 0) or None,
            "engine": engine_name, "engine_versions": original.get("engine_versions") or {},
            "paperlocale_version": original.get("paperlocale_version") or (
                "0.8.20" if engine_name == "paperlocale" else None),
            "ocr_models": ocr, "model_policy": original["model_policy"],
            "created_at": original.get("created_at") or utc_now(),
            "legacy": original.get("legacy") or {"v4_job_id": None, "v4_profile": None,
                                                "artifact_root": "v5/jobs"},
            "preserved_blocks": preserved,
            "preview": original.get("mode") == "preview" or original["model_policy"] == "preview",
        })
        if manifest["preview"]:
            manifest["title"] = str(manifest.get("title") or "Paper translation") + " [preview]"
        if engine_name == "paperlocale":
            manifest["engine_font_policy"] = "v5_source_style"
        else:
            manifest["engine_font_policy"] = "babeldoc_native"
        if self.fallback_from is not None:
            manifest["fallback_from"] = dict(self.fallback_from)
        return manifest

    def _artifacts(self) -> list[dict]:
        relative = {"source.pdf", "prepared.pdf", "ocr.json", "segments.jsonl",
                    "translations.jsonl", "glossary.json", "layout-plan.json", "qa/qa_report.json",
                    "native-ir/layout_detection.json", "native-ir/layout_plan.json",
                    "native-ir/source_locations.json", "native-ir/preservation_report.json",
                    "outputs/zh.pdf", "outputs/bilingual.pdf"}
        paths = set(relative)
        paths.update(
            str(path.relative_to(self.root))
            for directory in (
                "model-events",
                "checkpoints",
                "review-events",
                "translation-review-events",
            )
            for path in (self.root / directory).glob("*.json")
        )
        for name in (
            "tm",
            "review-result.json",
            "translation-review.json",
            "translation-review-inputs.jsonl",
        ):
            if (self.root / name).is_dir():
                paths.update(str(path.relative_to(self.root)) for path in
                             (self.root / name).glob("*.json"))
            elif (self.root / name).is_file():
                paths.add(name)
        records = []
        for name in sorted(paths):
            path = resolve_artifact(self.root, name)
            if path.is_symlink():
                raise JobRunnerError("symlink_artifact")
            if path.is_file():
                records.append({"path": name, "sha256": sha256_file(path),
                                "bytes": path.stat().st_size})
        return records

    def run(self) -> dict:
        from .queue import read_receipt

        manifest = load_manifest(self.root)
        self.manifest = manifest
        receipt_path = self.root / "receipts" / f"result-{self.attempt}.json"
        if receipt_path.is_symlink():
            raise CorruptReceipt("Symlink attempt receipt")
        if receipt_path.exists() and read_receipt(self.root, self.job_id, self.attempt) is None:
            raise CorruptReceipt("Corrupt attempt receipt")
        existing = read_receipt(self.root, self.job_id, self.attempt)
        if existing and existing["status"] != "running":
            return existing
        self.heartbeat.start()
        try:
            return self._execute(manifest, existing)
        except BaseException as error:
            status = "cancelled" if isinstance(error, KeyboardInterrupt) else "failed"
            self.heartbeat.finish(status, error=f"{type(error).__name__}:{error}")
            raise
        finally:
            self._stop_signal_handler()

    def _stop_signal_handler(self) -> None:
        handler = getattr(self, "_previous_sigterm", None)
        if handler is not None and threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, handler)

    def _execute(self, original: dict, existing: dict | None) -> dict:
        source = self.root / "source.pdf"
        source_sha = original["source_sha256"]
        intake = self._verify_checkpoint("intake", source_sha)
        if intake is None:
            import pymupdf as fitz

            with fitz.open(source) as document:
                pages = len(document)
            if original.get("source_pages") not in (None, 0, pages):
                raise JobRunnerError("source_page_count_mismatch")
            original["source_pages"] = pages
            original["created_at"] = original.get("created_at") or utc_now()
            write_json(self.root / "manifest.json", original)
            intake = self.checkpoints.write(
                "intake", {"source_sha256": source_sha, "source_pages": pages},
                input_sha256=source_sha, artifact_sha256=source_sha)
        elif original.get("source_pages") not in (None, 0, intake["payload"].get("source_pages")):
            raise JobRunnerError("source_page_count_mismatch")
        self.heartbeat.update("intake", 10, "Validated immutable source")
        prepared, ocr = self._run_ocr(source_sha, source_pages=intake["payload"]["source_pages"])
        self._ensure_paper_glossary(prepared)
        engine_name = original["engine"] if original["engine"] != "auto" else "paperlocale"
        version = (original.get("engine_versions") or {}).get(
            engine_name, "0.8.20" if engine_name == "paperlocale" else "0.8.1")
        context = EngineContext(
            job_id=self.job_id, source_sha256=source_sha, engine_version=version,
            font_policy=original.get("font_policy") or {},
            ocr_models=[ocr.get("requested_layout_model")]
            if ocr.get("requested_layout_model")
            else [],
            engine_input_sha256=sha256_file(prepared),
            model_policy=original["model_policy"],
            work_dir=self.root,
            translation_reviewer=self._review_translation_rejections,
        )
        self.heartbeat.update("translate", 25, f"Running {engine_name}")
        prior_manifest_path = self.root / "manifest.json"
        prior_manifest = json.loads(prior_manifest_path.read_text(encoding="utf-8"))
        if prior_manifest.get("engine") in {"paperlocale", "babeldoc"}:
            engine_name = prior_manifest["engine"]
            context = EngineContext(
                job_id=self.job_id, source_sha256=source_sha,
                language_in=context.language_in, language_out=context.language_out,
                engine_version=(prior_manifest.get("engine_versions") or {}).get(
                    engine_name, context.engine_version),
                font_policy=context.font_policy, ocr_models=context.ocr_models,
                engine_input_sha256=context.engine_input_sha256,
                model_policy=context.model_policy,
                work_dir=self.root,
                translation_reviewer=self._review_translation_rejections,
            )
        render_checkpoint = self.checkpoints.read("render")
        mono = resolve_artifact(self.root, "outputs/zh.pdf")
        dual = resolve_artifact(self.root, "outputs/bilingual.pdf")
        rendered = None
        fresh_render = False
        code_fingerprint = _render_code_fingerprint()
        if render_checkpoint and mono.is_file() and dual.is_file():
            payload = render_checkpoint.get("payload") or {}
            stale_render = (
                payload.get("mono_sha256") != sha256_file(mono)
                or payload.get("dual_sha256") != sha256_file(dual)
                or payload.get("code_fingerprint") != code_fingerprint
            )
            if stale_render:
                self._discard_render_evidence()
            else:
                document = CanonicalDocument.read(self.root, source_sha)
                review_path = self.root / "review-result.json"
                if review_path.is_file():
                    review = json.loads(review_path.read_text(encoding="utf-8"))
                    if not _matches_review_checkpoint(
                        self.root, review, document.segments, document.translations
                    ):
                        review_path.unlink(missing_ok=True)
                    else:
                        document.translations = review["translations"]
                        document.validate()
                translation_checkpoint = self.checkpoints.read("translate")
                if translation_checkpoint:
                    rendered = RenderedOutputs(mono, dual, document,
                                               json.loads((self.root / "qa-report.json").read_text(
                                                   encoding="utf-8")) if (
                                                   self.root / "qa-report.json").is_file() else None,
                                               {"engine": engine_name})
                else:
                    self._discard_render_evidence()
        if (
            rendered is None
            and original.get("requested_engine") == "auto"
            and engine_name == "babeldoc"
            and isinstance(prior_manifest.get("fallback_from"), dict)
            and prior_manifest["fallback_from"].get("code_fingerprint") != code_fingerprint
        ):
            # When upgraded engine/OCR/font_policy code invalidates (or precedes) a
            # prior BabelDOC fallback render on an engine='auto' job, retry
            # PaperLocale first so newly fixed PaperLocale issues (e.g. symbol
            # glyph fallback) get the higher-fidelity layout path; if PaperLocale
            # still fails with a fallback error, _fallback() records the current
            # code_fingerprint and drops back to BabelDOC cleanly.
            engine_name = "paperlocale"
            original.pop("fallback_from", None)
            context = EngineContext(
                job_id=self.job_id, source_sha256=source_sha,
                language_in=context.language_in, language_out=context.language_out,
                engine_version=(prior_manifest.get("engine_versions") or {}).get(
                    "paperlocale", "0.8.20"),
                font_policy=context.font_policy, ocr_models=context.ocr_models,
                engine_input_sha256=context.engine_input_sha256,
                model_policy=context.model_policy,
                work_dir=self.root,
                translation_reviewer=self._review_translation_rejections,
            )
        if rendered is None:
            try:
                provider, rendered = self._engine(engine_name, context, prepared)
            except Exception as error:
                if engine_name != "paperlocale" or original["requested_engine"] != "auto":
                    raise
                rendered = self._fallback(error, context, prepared)
                engine_name = "babeldoc"
            finally:
                self._close(provider if "provider" in locals() else None)
            fresh_render = True
        if not isinstance(rendered, RenderedOutputs) or not rendered.mono.is_file():
            raise JobRunnerError("engine_render_missing")
        mono = resolve_artifact(self.root, "outputs/zh.pdf")
        dual = resolve_artifact(self.root, "outputs/bilingual.pdf")
        if rendered.mono.resolve() != mono.resolve():
            _copy_fsynced(rendered.mono, mono)
        if rendered.dual is not None:
            if rendered.dual.resolve() != dual.resolve():
                _copy_fsynced(rendered.dual, dual)
        else:
            from .postprocess.dual import build_dual_pdf

            build_dual_pdf(source, mono, dual)
        document = rendered.document
        if document is None:
            document = self.engines[engine_name].extract_ir(self.root, rendered)
        document.validate()
        if document.document_sha256 != source_sha:
            raise JobRunnerError("canonical_document_source_mismatch")
        if not (self.root / "glossary.json").is_file():
            write_json(self.root / "glossary.json", {
                "schema_version": "1.0", "pack_id": "generic-academic", "version": "1.0",
                "content_sha256": _json_sha([]), "source_language": context.language_in,
                "target_language": context.language_out, "terms": [],
            })
        original_mode = original["mode"]
        if original_mode in REDO_MODES and fresh_render:
            previous = self._redo_reference(original)[1]["document"]
            if original_mode == "redo-layout":
                from .providers.lifecycle import prepare_redo_layout

                document.translations = list(prepare_redo_layout(
                    document, previous, model_policy=original["model_policy"]).translations)
        document.write(self.root)
        if original_mode == "redo-layout" and not (self.root / "model-events" / "redo-layout.json").exists():
            write_json(self.root / "model-events" / "redo-layout.json", {
                "schema_version": "1.0", "batch_id": "redo-layout", "status": "succeeded",
                "provider": "translation-memory",
                "occurrences": [{"occurrence_id": row["occurrence_id"], "status": "tm_hit",
                                 "route_reason": "redo_layout_translation_reused"}
                                for row in document.translations],
            })
        self._persist_tm(document, context)
        document = self._review(document, context)
        document.write(self.root)
        self._persist_tm(document, context)
        translation_checkpoint = self._translation_checkpoint(document)
        self.checkpoints.write("render", {"mono_sha256": sha256_file(mono),
                                          "dual_sha256": sha256_file(dual),
                                          "code_fingerprint": code_fingerprint},
                               input_sha256=translation_checkpoint["translation_sha256"],
                               artifact_sha256=_json_sha([sha256_file(mono), sha256_file(dual)]))
        self.heartbeat.update("qa", 80, "Running independent quality gate")
        manifest = self._manifest(original, prepared=prepared, ocr=ocr,
                                  engine_name=engine_name, context=context)
        if not manifest.get("engine_versions"):
            manifest["engine_versions"] = {engine_name: context.engine_version}
        output_records = {
            "mono": {"path": "outputs/zh.pdf", "sha256": sha256_file(mono), "bytes": mono.stat().st_size},
            "dual": {"path": "outputs/bilingual.pdf", "sha256": sha256_file(dual), "bytes": dual.stat().st_size},
        }
        manifest["artifacts"] = self._artifacts()
        write_json(self.root / "manifest.json", manifest)
        if self.evaluate:
            report = self.evaluate(self.root, manifest, output_records)
        else:
            from .quality.gate import evaluate as evaluate_gate

            report = evaluate_gate(self.root, manifest, output_records)
        requested_records = {kind: record for kind, record in output_records.items()
                             if kind in original["outputs"]}
        review_status = None
        review_path = self.root / "review-result.json"
        if review_path.is_file():
            review_status = json.loads(review_path.read_text(encoding="utf-8")).get("status")
        if report["status"] != "blocked" and review_status == "manual_review":
            report["status"] = "manual_review"
            report["warnings"] = sorted(set(
                list(report.get("warnings") or []) + ["manual_review_required"]))
        report["output_sha256"] = _json_sha({kind: record["sha256"]
                                            for kind, record in requested_records.items()})
        write_json(self.root / "qa-report.json", report)
        self.checkpoints.write("qa", {"report_sha256": sha256_file(self.root / "qa-report.json"),
                                      "status": report["status"], **output_records},
                               input_sha256=_json_sha(manifest["artifacts"]),
                               artifact_sha256=sha256_file(self.root / "qa-report.json"))
        # The manifest remains the complete artifact inventory after final QA.
        manifest["artifacts"] = self._artifacts()
        write_json(self.root / "manifest.json", manifest)
        events = self._model_events()
        self.heartbeat.model_events = events
        if report["status"] != "blocked":
            for stale in self.root.glob("*.stale-*"):
                if stale.is_dir():
                    shutil.rmtree(stale, ignore_errors=True)
                else:
                    try:
                        stale.unlink()
                    except OSError:
                        pass
            for scratch_pat in (
                "babeldoc-work/prepared/translated.pdf",
                "babeldoc-work/prepared/temp_subset_*.pdf",
                "babeldoc-work/prepared/input.pdf",
            ):
                for scratch_pdf in self.root.glob(scratch_pat):
                    if scratch_pdf.is_file():
                        try:
                            scratch_pdf.unlink()
                        except OSError:
                            pass
        outputs = {kind: record["sha256"] for kind, record in requested_records.items()}
        result = self.heartbeat.finish("succeeded", message=f"qa:{report['status']}",
                                       outputs=outputs)
        return {**result, "qa_status": report["status"], "engine": engine_name,
                "qa_report_sha256": sha256_file(self.root / "qa-report.json")}


def run_job(root: Path = Path("/work"), attempt: int | None = None, **options) -> dict:
    if attempt is None:
        configured = os.environ.get("PAPER_AUTO_ATTEMPT")
        dispatch_attempt = Path(root) / "dispatch-attempt.json"
        if configured is not None:
            attempt = int(configured)
        elif dispatch_attempt.is_file():
            attempt = json.loads(dispatch_attempt.read_text(encoding="utf-8"))["attempt"]
        else:
            attempt = 1
    runtime = JobRuntime(Path(root), attempt=attempt, **options)

    def cancel(_signum, _frame):
        runtime.cancelled.set()
        raise KeyboardInterrupt

    if threading.current_thread() is threading.main_thread():
        runtime._previous_sigterm = signal.signal(signal.SIGTERM, cancel)
    return runtime.run()


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Run one Paper AutoTranslate V5 job")
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=Path(os.environ.get("PAPER_AUTO_JOB_DIR", "/work")),
        help="Path to the job working directory (default: $PAPER_AUTO_JOB_DIR or /work)",
    )
    parser.add_argument("--attempt", type=int, default=None)
    args = parser.parse_args(argv)
    try:
        result = run_job(root=args.work_dir, attempt=args.attempt)
    except Exception as error:
        print(f"job failed: {type(error).__name__}:{error}", flush=True)
        return 1
    print(json.dumps({"job_id": result["job_id"], "status": result["status"],
                      "qa_status": result.get("qa_status")}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
