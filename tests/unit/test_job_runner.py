from __future__ import annotations

import json
from pathlib import Path

import fitz
import pytest

from paper_auto.engines.base import RenderedOutputs
from paper_auto.engines.paperlocale import PaperLocaleEngineError
from paper_auto.ir import sha256_file, write_json
from paper_auto.job_runner import (
    CorruptReceipt,
    JobRunnerError,
    JobRuntime,
    ReceiptHeartbeat,
    validate_manifest,
)
from paper_auto.queue import read_checkpoint, read_receipt


def make_pdf(path: Path, text="Native scientific paper body text is long enough to classify.") -> None:
    with fitz.open() as document:
        page = document.new_page(width=300, height=400)
        page.insert_text((20, 40), text, fontsize=12)
        document.save(path)


def job_dir(tmp_path: Path, *, engine="paperlocale", scan=False) -> Path:
    root = tmp_path / ("a" * 64)
    root.mkdir(parents=True)
    make_pdf(root / "source.pdf", "" if scan else None)
    manifest = {
        "schema_version": "1.0", "job_id": root.name, "source_sha256": sha256_file(root / "source.pdf"),
        "profile_hash": "b" * 64, "engine": engine, "mode": "translate",
        "model_policy": "quality", "outputs": ["mono", "dual"], "artifacts": [],
    }
    write_json(root / "manifest.json", manifest)
    return root


class Provider:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeEngine:
    name = "paperlocale"

    def __init__(self, calls, *, fail=False,
                 source_text="Native scientific paper body text is long enough to classify."):
        self.calls = calls
        self.fail = fail
        self.source_text = source_text

    def run(self, source, work_dir, context, provider, checkpoint):
        from paper_auto.ir import occurrence_id, segment_id

        self.calls.append(("run", source, context))
        if self.fail:
            raise PaperLocaleEngineError("paperlocale_preflight_failed", "unsupported layout")
        mono = work_dir / "render.pdf"
        with fitz.open(source) as original:
            with fitz.open() as rendered:
                page = rendered.new_page(width=300, height=400)
                page.insert_text((20, 40), "科学论文正文", fontname="china-s", fontsize=12)
                rendered.save(mono)
            source_pages = len(original)
        occurrence = occurrence_id(context.source_sha256, [[1, 20.0, 40.0, 78]])
        source = self.source_text
        import hashlib

        document = __import__("paper_auto.ir", fromlist=["CanonicalDocument"]).CanonicalDocument(
            context.source_sha256,
            [{"schema_version": "1.0", "document_sha256": context.source_sha256,
              "segment_id": segment_id(source), "occurrence_id": occurrence, "kind": "body",
              "source": source, "locations": [{"page": 1, "bbox": [20, 25, 250, 55],
                                                "frame_id": occurrence}],
              "protected_objects": [], "font_style": {}, "glossary_version": "1.0"}],
            [{"schema_version": "1.0", "document_sha256": context.source_sha256,
              "segment_id": segment_id(source), "occurrence_id": occurrence,
              "target": "科学论文正文", "provider": "index", "requested_model": "Index-35B",
              "actual_model": "Index-35B", "route_reason": "preferred_available",
              "validation_status": "passed", "quality_flags": [],
              "translation_sha256": hashlib.sha256("科学论文正文".encode()).hexdigest(),
              "updated_at": "2026-12-05T00:00:00+00:00"}],
        )
        document.write(work_dir)
        write_json(work_dir / "model-events" / "batch.json", {
            "batch_id": "batch", "requested_model": "Index-35B", "actual_model": "Index-35B",
            "occurrences": [{"occurrence_id": occurrence, "status": "succeeded"}],
        })
        checkpoint.write("translate", {"segment_ids": [segment_id(source)]},
                         input_sha256=context.source_sha256, artifact_sha256=context.source_sha256)
        checkpoint.write("render", {"rendered_sha256": sha256_file(mono)},
                         input_sha256=context.source_sha256, artifact_sha256=sha256_file(mono))
        checkpoint.write("qa", {"upstream": True}, input_sha256=context.source_sha256,
                         artifact_sha256=sha256_file(mono))
        write_json(work_dir / "qa-report.json", {
            "schema_version": "1.0", "status": "passed", "errors": [],
            "blocking_errors": [], "warnings": [], "visual_inspection_required": False,
            "engine_evidence": "fake_engine",
        })
        return RenderedOutputs(mono, None, document, {"status": "passed", "errors": []},
                               {"engine": self.name, "source_pages": source_pages})

    def extract_ir(self, work_dir, rendered):
        return rendered.document


def runtime(root, calls, *, engines=None, preparer=None, heartbeat_interval=0.01, attempt=1):
    def provider_factory(_runtime, _context):
        return Provider()

    def evaluate(_root, manifest, outputs):
        assert set(outputs) == {"mono", "dual"}
        assert manifest["job_id"] == root.name
        assert all(not Path(row["path"]).is_absolute() for row in manifest["artifacts"])
        return {
            "schema_version": "1.0", "status": "passed", "blocking_errors": [],
            "warnings": [], "coverage": {"eligible": 1, "translated": 1, "preserved_exceptions": 0},
            "protected": {"formulas": 0, "objects": 0}, "quantities": {"expected": 0, "matched": 0},
            "pages": [], "models": {"Index-35B": 1}, "ocr": manifest["ocr_models"],
            "engine": {"name": manifest["engine"]}, "source_sha256": manifest["source_sha256"],
            "output_sha256": next(iter(outputs.values()))["sha256"],
            "generated_at": "2026-12-05T00:00:00+00:00",
        }

    def native_prepare(source, work, _gateway=None):
        if preparer is not None:
            return preparer(source, work, _gateway)
        destination = work / "prepared.pdf"
        destination.write_bytes(source.read_bytes())
        payload = {"source_sha256": sha256_file(source), "pages": [],
                   "requested_layout_model": None, "actual_model": None,
                   "provider_model_evidence": None, "evidence": "not_requested",
                   "provider_job_ids": [], "recognized_characters": 0,
                   "prepared_sha256": sha256_file(destination), "fallback_reason": None}
        write_json(work / "ocr.json", payload)
        return destination, payload

    return JobRuntime(root, engines=engines or {"paperlocale": FakeEngine(calls)},
                      provider_factory=provider_factory, ocr_factory=lambda _: Provider(),
                      ocr_preparer=native_prepare, evaluate=evaluate,
                      heartbeat_interval=heartbeat_interval, attempt=attempt)


def test_native_job_resume_skips_ocr_and_translation(tmp_path, monkeypatch):
    root = job_dir(tmp_path)
    calls = []
    provider = Provider()
    engine = FakeEngine(calls)
    runner = runtime(root, calls, engines={"paperlocale": engine})
    runner.provider_factory = lambda *_: provider
    # Never consult deployment credentials or clients from a native job.
    monkeypatch.setattr(runner, "_ocr_gateway", lambda: pytest.fail("native OCR contacted gateway"))
    result = runner.run()
    assert result["status"] == "succeeded"
    assert len(calls) == 1
    assert provider.closed
    assert read_checkpoint(root, root.name, "intake")["payload"]["source_pages"] == 1
    assert read_checkpoint(root, root.name, "ocr")["artifact_sha256"] == sha256_file(root / "prepared.pdf")
    assert (root / "ocr.json").is_file()
    assert sha256_file(root / "outputs/zh.pdf") == result["outputs"]["mono"]
    assert sha256_file(root / "outputs/bilingual.pdf") == result["outputs"]["dual"]
    assert result["model_events"][0]["batch_id"] == "batch"
    assert read_receipt(root, root.name, 1)["status"] == "succeeded"
    assert "database_url" not in (root / "manifest.json").read_text()
    # A new attempt reuses the successful OCR/translation/render checkpoints.
    before = read_receipt(root, root.name, 1)
    second = runtime(root, calls)
    second.run()
    assert len(calls) == 1
    assert read_receipt(root, root.name, 1) == before
    assert read_checkpoint(root, root.name, "translate")


def test_runtime_preserves_orphaned_prepared_pdf_before_ocr_retry(tmp_path):
    root = job_dir(tmp_path, scan=True)
    orphan = root / "prepared.pdf"
    orphan.write_bytes(b"invalid partial output")
    original = orphan.read_bytes()
    calls = []
    runner = runtime(root, calls)
    prepared, _receipt = runner._run_ocr(
        sha256_file(root / "source.pdf"), source_pages=1)
    assert prepared.is_file()
    assert prepared.read_bytes() != original
    preserved = list(root.glob("prepared.invalid-*.pdf"))
    assert len(preserved) == 1
    assert preserved[0].read_bytes() == original


def test_type1_repair_maps_glyph_ids_to_program_character_codes():
    from paper_auto.ocr.text_layer import repair_type1_cmaps

    class Page:
        number = 0

        def get_fonts(self, full=True):
            return [(1, "pfa", "Type1", "CMEX10", "F1", "", 0)]

        def get_texttrace(self):
            return [{"font": "CMEX10", "chars": [
                (0xFFFD, glyph, (0, 0), (0, 0, 1, 1)) for glyph in (1, 2, 3, 4)
            ]}]

    class Document:
        def __init__(self):
            self.pages = [Page()]
            self.streams = {}

        def __iter__(self):
            return iter(self.pages)

        def xref_get_key(self, xref, key):
            if xref == 1 and key == "Subtype":
                return "name", "/Type1"
            if xref == 1 and key == "BaseFont":
                return "name", "/CMEX10"
            if xref == 1 and key == "FontDescriptor":
                return "xref", "10 0 R"
            if xref == 10 and key == "CharSet":
                return "string", "(/parenleftbig/parenleftbigg/parenrightbig/parenrightbigg)"
            if xref == 10 and key == "FontFile":
                return "xref", "11 0 R"
            return "null", "null"

        def xref_stream(self, xref):
            return self.streams[xref]

        def get_new_xref(self):
            return 12

        def update_object(self, xref, value):
            pass

        def update_stream(self, xref, value):
            self.streams[xref] = value

        def xref_set_key(self, xref, key, value):
            pass

    document = Document()
    document.streams[11] = b"""%!PS-AdobeFont-1.0
/Encoding 256 array
0 1 255 {1 index exch /.notdef put} for
dup 0 /parenleftbig put
dup 1 /parenrightbig put
dup 18 /parenleftbigg put
dup 19 /parenrightbigg put
readonly def
currentfile eexec
"""
    repairs = repair_type1_cmaps(document)
    assert {(code, value) for row in repairs for code, value in row["mapping"].items()} == {
        ("0", 40), ("1", 41), ("18", 40), ("19", 41)}


def test_type1_pdf_differences_override_program_encoding():
    from paper_auto.ocr.text_layer import repair_type1_cmaps

    class Page:
        number = 0

        def get_fonts(self, full=True):
            return [(1, "pfa", "Type1", "Fixture", "F1", "", 0)]

        def get_texttrace(self):
            return [{"font": "Fixture", "chars": [
                (0xFFFD, 2, (0, 0), (0, 0, 1, 1)),
            ]}]

    class Document:
        def __init__(self):
            self.streams = {}

        def __iter__(self):
            return iter([Page()])

        def xref_get_key(self, xref, key):
            values = {
                (1, "Subtype"): ("name", "/Type1"),
                (1, "BaseFont"): ("name", "/Fixture"),
                (1, "FontDescriptor"): ("xref", "10 0 R"),
                (1, "Encoding"): ("dict", "<< /Differences [65 /C 67 /D] >>"),
                (10, "CharSet"): ("string", "(/A/C/D)"),
                (10, "FontFile"): ("xref", "11 0 R"),
            }
            return values.get((xref, key), ("null", "null"))

        def xref_stream(self, xref):
            return self.streams[xref]

        def get_new_xref(self):
            return 12

        def update_object(self, xref, value):
            pass

        def update_stream(self, xref, value):
            self.streams[xref] = value

        def xref_set_key(self, xref, key, value):
            pass

    document = Document()
    document.streams[11] = b"""%!PS-AdobeFont-1.0
/Encoding 256 array
0 1 255 {1 index exch /.notdef put} for
dup 65 /A put
dup 67 /C put
readonly def
currentfile eexec
"""
    repairs = repair_type1_cmaps(document)
    assert {(code, value) for row in repairs for code, value in row["mapping"].items()} == {
        ("65", 67)}
    assert all("67" not in row["mapping"] for row in repairs)


def test_runtime_ocr_allows_native_cmap_repair_with_pixel_check(tmp_path, monkeypatch):
    from paper_auto.ocr import text_layer
    from paper_auto.ocr.text_layer import repair_type1_cmaps, source_pixels

    checked_pixels = []
    def checked_source_pixels(page):
        checked_pixels.append(page.number + 1)
        return source_pixels(page)
    monkeypatch.setattr(text_layer, "source_pixels", checked_source_pixels)

    root = job_dir(tmp_path)
    with fitz.open() as document:
        page = document.new_page(width=300, height=400)
        page.insert_text((30, 50), "Native scientific paper body text is long enough.", fontname="helv")
        font_xref = page.get_fonts()[0][0]
        document.xref_set_key(font_xref, "Encoding",
                              "<< /Type /Encoding /BaseEncoding /WinAnsiEncoding /Differences [65 /Delta] >>")
        document.xref_set_key(font_xref, "Differences", "[65 /Delta]")
        document.update_stream(page.get_contents()[0], b"q BT /helv 11 Tf 1 0 0 1 30 350 Tm [<00>] TJ ET Q")
        document.new_page(width=300, height=400)
        shared_page = document.new_page(width=300, height=400)
        shared_page.insert_text((30, 50), "Another native page sharing the repaired scientific font.",
                                fontname="helv")
        assert shared_page.get_fonts()[0][0] == font_xref
        document.save(root / "source.pdf")
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["source_sha256"] = sha256_file(root / "source.pdf")
    write_json(root / "manifest.json", manifest)
    with fitz.open(root / "source.pdf") as original:
        pixels = source_pixels(original[0])

    def prepare(source, work, _gateway=None):
        with fitz.open(source) as original:
            with fitz.open() as prepared:
                prepared.insert_pdf(original)
                repairs = repair_type1_cmaps(prepared)
                prepared.save(work / "prepared.pdf")
        payload = {"source_sha256": sha256_file(source),
                   "pages": [{"page": 1, "classification": "native"},
                             {"page": 2, "classification": "ocr"},
                             {"page": 3, "classification": "native"}],
                   "requested_layout_model": "PaddleOCR-VL-1.6", "actual_model": None,
                   "provider_model_evidence": None, "evidence": "requested_only",
                   "provider_job_ids": ["job"], "recognized_characters": 0,
                   "prepared_sha256": sha256_file(work / "prepared.pdf"),
                   "fallback_reason": None, "cmap_repairs": repairs}
        write_json(work / "ocr.json", payload)
        return work / "prepared.pdf", payload

    runner = runtime(root, [], preparer=prepare)
    prepared, receipt = runner._run_ocr(manifest["source_sha256"], source_pages=3)
    assert receipt["cmap_repairs"][0]["pages"] == [1, 3]
    assert checked_pixels == [1, 1, 3, 3]
    with fitz.open(root / "source.pdf") as original, fitz.open(prepared) as document:
        assert source_pixels(document[0]) == pixels
        assert document[0].get_text().startswith("∆")
        assert source_pixels(document[2]) == source_pixels(original[2])
        assert document[2].get_text() == original[2].get_text()


def test_ocr_checkpoint_prevents_second_request(tmp_path):
    root = job_dir(tmp_path, scan=True)
    calls = []
    requests = []

    def prepare(source, work, gateway):
        requests.append(source)
        output = work / "prepared.pdf"
        make_pdf(output, "Recovered OCR text")
        payload = {"source_sha256": sha256_file(source), "pages": [{"page": 1, "classification": "ocr"}],
                   "requested_layout_model": "PaddleOCR-VL-1.8", "actual_model": None,
                   "provider_model_evidence": None, "evidence": "requested_only",
                   "provider_job_ids": ["job"], "recognized_characters": 10,
                   "prepared_sha256": sha256_file(output), "fallback_reason": None}
        write_json(work / "ocr.json", payload)
        return output, payload

    runner = runtime(root, calls, preparer=prepare)
    runner.run()
    assert len(requests) == 1
    _, engine_source, context = calls[0]
    assert engine_source == root / "prepared.pdf"
    assert context.source_sha256 == sha256_file(root / "source.pdf")
    assert context.engine_input_sha256 == sha256_file(root / "prepared.pdf")
    runner.run()
    assert len(requests) == 1


def test_render_checkpoint_resume_skips_engine_and_ocr(tmp_path):
    root = job_dir(tmp_path)
    calls = []
    runner = runtime(root, calls)
    result = runner.run()
    # A new attempt with no available engine/provider still recovers the
    # already durable translation/render evidence.
    resumed = JobRuntime(
        root, attempt=2, engines={},
        evaluate=lambda _root, manifest, outputs: {
            "schema_version": "1.0", "status": "passed", "blocking_errors": [],
            "warnings": [], "coverage": {"eligible": 1, "translated": 1, "preserved_exceptions": 0},
            "protected": {"formulas": 0, "objects": 0}, "quantities": {"expected": 0, "matched": 0},
            "pages": [], "models": {}, "ocr": {}, "engine": {},
            "source_sha256": manifest["source_sha256"],
            "output_sha256": outputs["mono"]["sha256"], "generated_at": "now",
        },
    )
    second = resumed.run()
    assert len(calls) == 1
    assert second["outputs"] == result["outputs"]


def test_render_checkpoint_without_code_fingerprint_forces_rerender(tmp_path):
    """A checkpoint written before the ledger code changed must not be replayed."""
    from paper_auto.queue import write_checkpoint

    root = job_dir(tmp_path)
    calls = []
    runtime(root, calls).run()
    assert len(calls) == 1

    stored = read_checkpoint(root, root.name, "render")
    payload = {key: value for key, value in stored["payload"].items()
               if key != "code_fingerprint"}
    write_checkpoint(root, root.name, "render", payload,
                     input_sha256=stored["input_sha256"],
                     artifact_sha256=stored["artifact_sha256"])
    # The saved review describes the ledger that is about to be rebuilt.
    saved = json.loads((root / "review-result.json").read_text(encoding="utf-8"))
    saved["translations_sha256"] = "0" * 64
    write_json(root / "review-result.json", saved)

    runtime(root, calls, attempt=2).run()
    assert len(calls) == 2
    assert read_checkpoint(root, root.name, "render")["payload"]["code_fingerprint"]


def test_render_checkpoint_from_changed_code_forces_rerender(tmp_path, monkeypatch):
    import paper_auto.job_runner as job_runner

    root = job_dir(tmp_path)
    calls = []
    runtime(root, calls).run()
    assert len(calls) == 1
    assert read_checkpoint(root, root.name, "render")["payload"]["code_fingerprint"]

    monkeypatch.setattr(job_runner, "_render_code_fingerprint", lambda: "f" * 64)
    runtime(root, calls, attempt=2).run()
    assert len(calls) == 2


def test_receipt_corruption_and_terminal_immutability(tmp_path):
    root = job_dir(tmp_path)
    calls = []
    runner = runtime(root, calls)
    runner.run()
    original = (root / "receipts/result-1.json").read_bytes()
    write_receipt = __import__("paper_auto.queue", fromlist=["write_receipt"]).write_receipt
    with pytest.raises(ValueError, match="terminal"):
        write_receipt(root, root.name, 1, "intake", "failed", error="late")
    assert (root / "receipts/result-1.json").read_bytes() == original
    corrupt = job_dir(tmp_path / "bad")
    (corrupt / "receipts").mkdir()
    (corrupt / "receipts/result-1.json").write_text("{bad")
    with pytest.raises(CorruptReceipt):
        runtime(corrupt, []).run()


def test_receipt_heartbeat_changes_only_running_attempt(tmp_path):
    root = job_dir(tmp_path)
    heartbeat = ReceiptHeartbeat(root, root.name, 1, interval=0.005)
    heartbeat.start()
    first = read_receipt(root, root.name, 1)
    assert first["heartbeat_at"]
    heartbeat.update("ocr", 40, "Recognizing")
    heartbeat.finish("succeeded", outputs={"mono": "c" * 64})
    final = read_receipt(root, root.name, 1)
    with pytest.raises(ValueError, match="terminal"):
        heartbeat.refresh()
    assert read_receipt(root, root.name, 1) == final


def test_source_identity_and_manifest_routing_are_strict(tmp_path):
    root = job_dir(tmp_path)
    manifest = json.loads((root / "manifest.json").read_text())
    (root / "source.pdf").write_bytes(b"changed")
    with pytest.raises(JobRunnerError, match="source_sha_mismatch"):
        validate_manifest(root, manifest)
    make_pdf(root / "source.pdf")
    manifest["source_sha256"] = sha256_file(root / "source.pdf")
    manifest["engine"] = "babeldoc-evil"
    with pytest.raises(JobRunnerError, match="engine"):
        validate_manifest(root, manifest)
    manifest["engine"] = "auto"
    manifest["job_id"] = "c" * 64
    with pytest.raises(JobRunnerError, match="identity"):
        validate_manifest(root, manifest)


def test_auto_engine_fallback_whitelist(tmp_path):
    root = job_dir(tmp_path, engine="auto")
    calls = []
    runtime(root, calls, engines={
        "paperlocale": FakeEngine(calls, fail=True),
        "babeldoc": FakeEngine(calls),
    }).run()
    assert [call[0] for call in calls] == ["run", "run"]
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["engine"] == "babeldoc"
    assert manifest["engine_font_policy"] == "babeldoc_native"
    assert manifest["fallback_from"]["engine"] == "paperlocale"
    assert manifest["fallback_from"]["reason"] == "paperlocale_preflight_failed"

    # Explicit engine='paperlocale' must never silently fall back.
    explicit = job_dir(tmp_path / "explicit", engine="paperlocale")
    calls = []
    with pytest.raises(PaperLocaleEngineError, match="unsupported layout"):
        runtime(explicit, calls, engines={
            "paperlocale": FakeEngine(calls, fail=True),
            "babeldoc": FakeEngine(calls),
        }).run()
    assert [call[0] for call in calls] == ["run"]

    # Preservation limitation in auto mode falls back cleanly and archives partial model events.
    pres = job_dir(tmp_path / "preservation", engine="auto")
    (pres / "model-events").mkdir(parents=True, exist_ok=True)
    (pres / "model-events" / "stale.json").write_text('{"events": []}', encoding="utf-8")
    calls = []
    pres_engine = FakeEngine(calls)
    pres_engine.run = lambda *args: (_ for _ in ()).throw(
        PaperLocaleEngineError("paperlocale_preservation_failed", "第9页保护区域像素发生变化"))
    runtime(pres, calls, engines={"paperlocale": pres_engine,
                                  "babeldoc": FakeEngine(calls)}).run()
    pres_manifest = json.loads((pres / "manifest.json").read_text())
    assert pres_manifest["engine"] == "babeldoc"
    assert pres_manifest["fallback_from"]["reason"] == "paperlocale_preservation_failed"
    assert (pres / "paperlocale" / "model-events-archive" / "stale.json").is_file()

    root = job_dir(tmp_path / "content", engine="auto")
    calls = []
    broken = FakeEngine(calls)
    broken.run = lambda *args: (_ for _ in ()).throw(
        PaperLocaleEngineError("scientific_validation_failed", "content failed"))
    with pytest.raises(PaperLocaleEngineError, match="content failed"):
        runtime(root, calls, engines={"paperlocale": broken,
                                     "babeldoc": FakeEngine(calls)}).run()
    assert calls == []


def test_job_runner_never_imports_cloud_or_database_clients():
    import paper_auto.job_runner as module

    source = Path(module.__file__).read_text()
    assert "from .publish" not in source
    assert "from .db" not in source
    assert "from .models" not in source
    assert "DATABASE_URL" not in source


def test_preview_is_marked_but_never_published(tmp_path):
    root = job_dir(tmp_path)
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["mode"] = "preview"
    write_json(root / "manifest.json", manifest)
    result = runtime(root, []).run()
    assert result["status"] == "succeeded"
    stored = json.loads((root / "manifest.json").read_text())
    assert stored["preview"] is True
    assert not (root / "publication-events.json").exists()


POLICY = {
    "model_family": "Index-Translate", "preferred_size_b": 35, "fallback_sizes_b": [9],
    "preview_sizes_b": [9, 2], "preferred_model_id": "Index-Translate-35B-A3B",
}


def install_policy(root):
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["index_policy"] = POLICY
    write_json(root / "manifest.json", manifest)


class ReviewingEngine(FakeEngine):
    def __init__(self, calls, *, target="能量为 12 MeV。", flags=None, actual="Index-35B"):
        super().__init__(calls, source_text="Energy is 12 MeV.")
        self.target = target
        self.flags = flags or []
        self.actual = actual

    def run(self, source, work_dir, context, provider, checkpoint):
        from paper_auto.ir import CanonicalDocument, occurrence_id, segment_id

        self.calls.append(("run", source, context))
        mono = work_dir / "render.pdf"
        make_pdf(mono, self.target)
        occurrence = occurrence_id(context.source_sha256, [[1, 20.0, 40.0, 78]])
        source_text = self.source_text
        import hashlib

        document = CanonicalDocument(
            context.source_sha256,
            [{"schema_version": "1.0", "document_sha256": context.source_sha256,
              "segment_id": segment_id(source_text), "occurrence_id": occurrence, "kind": "body",
              "source": source_text, "locations": [{"page": 1, "bbox": [20, 25, 250, 55],
                                                    "frame_id": occurrence}],
              "protected_objects": [], "font_style": {}, "glossary_version": "1.0"}],
            [{"schema_version": "1.0", "document_sha256": context.source_sha256,
              "segment_id": segment_id(source_text), "occurrence_id": occurrence,
              "target": self.target, "provider": "index", "requested_model": "Index-35B",
              "actual_model": self.actual, "route_reason": "preferred_available",
              "validation_status": "passed", "quality_flags": self.flags,
              "translation_sha256": hashlib.sha256(self.target.encode()).hexdigest(),
              "updated_at": "2026-12-05T00:00:00+00:00"}],
        )
        document.write(work_dir)
        checkpoint.write("translate", {"segment_ids": [segment_id(source_text)]},
                         input_sha256=context.source_sha256, artifact_sha256=context.source_sha256)
        return RenderedOutputs(mono, None, document, {"status": "passed", "errors": []})


class FakeReviewer:
    model = "step-5"

    def __init__(self, decision="accept", target="能量修订为 12 MeV。"):
        self.decision, self.target, self.calls = decision, target, []

    def review_or_block(self, request, budget, validator=None):
        from paper_auto.providers.index import ReviewRejected, ReviewResponse

        budget.admit(request)
        self.calls.append(request)
        if self.decision == "reject":
            raise ReviewRejected("unsafe_revision")
        if self.decision == "revise":
            errors = validator(self.target)
            if errors:
                raise ReviewRejected("review_revision_failed:" + ";".join(errors))
        return ReviewResponse(request.segment_id, self.decision, self.target, [], self.model, 1)


def test_translation_review_revises_revalidates_and_resumes_once(tmp_path):
    root = job_dir(tmp_path)
    reviewer = FakeReviewer("revise", target="人工智能（AI）方法。")
    runner = runtime(root, [])
    runner.reviewer_factory = lambda _runtime: reviewer
    rows = [
        {
            "id": "segment-ai",
            "source": "AI methods.",
            "target": "人工智能方法。",
            "errors": ["abbreviation 标记缺失：{'AI': 1}"],
        }
    ]

    def validate(row, target):
        return [] if "AI" in target else ["abbreviation 标记缺失：{'AI': 1}"]

    approved = runner._review_translation_rejections(rows, validate)
    assert approved[0]["target"] == "人工智能（AI）方法。"
    assert approved[0]["v5_provenance"]["review_evidence"]["actual_model"] == "step-5"
    assert "degraded_model" in approved[0]["v5_provenance"]["quality_flags"]
    assert len(reviewer.calls) == 1
    resumed = runtime(root, [])
    resumed.reviewer_factory = lambda _runtime: reviewer
    assert resumed._review_translation_rejections(rows, validate) == approved
    assert len(reviewer.calls) == 1
    saved = json.loads((root / "translation-review.json").read_text())
    assert len(saved["segments"]) == 1


def test_translation_review_rejects_invalid_revision(tmp_path):
    from paper_auto.providers.index import ReviewRejected

    root = job_dir(tmp_path)
    reviewer = FakeReviewer("revise", target="仍然缺少缩写。")
    runner = runtime(root, [])
    runner.reviewer_factory = lambda _runtime: reviewer
    rows = [
        {
            "id": "segment-ai",
            "source": "AI methods.",
            "target": "人工智能方法。",
            "errors": ["abbreviation 标记缺失：{'AI': 1}"],
        }
    ]
    with pytest.raises(ReviewRejected, match="review_revision_failed"):
        runner._review_translation_rejections(
            rows,
            lambda _row, target: [] if "AI" in target else ["abbreviation 标记缺失"],
        )
    assert len(reviewer.calls) == 1
    assert not (root / "translation-review.json").exists()
    failures = list((root / "translation-review-failures").glob("*.json"))
    assert len(failures) == 1
    failure = json.loads(failures[0].read_text())
    assert failure["segment_id"] == "segment-ai"
    assert failure["target"] == "人工智能方法。"
    assert failure["review_target"] is None
    assert "review_revision_failed" in failure["failure"]


def test_translation_review_requires_configuration_for_unreviewed_rows(tmp_path, monkeypatch):
    monkeypatch.delenv("PAPER_AUTO_STEPFUN_BASE_URL", raising=False)
    monkeypatch.delenv("PAPER_AUTO_STEPFUN_KEY_FILE", raising=False)
    root = job_dir(tmp_path)
    runner = runtime(root, [])
    rows = [
        {
            "id": "segment-ai",
            "source": "AI methods.",
            "target": "人工智能方法。",
            "errors": ["abbreviation 标记缺失：{'AI': 1}"],
        }
    ]
    with pytest.raises(JobRunnerError, match="translation_reviewer_not_configured"):
        runner._review_translation_rejections(rows, lambda _row, _target: [])


def test_runtime_missing_reviewer_preserves_manual_review(tmp_path, monkeypatch):
    monkeypatch.delenv("PAPER_AUTO_STEPFUN_BASE_URL", raising=False)
    monkeypatch.delenv("PAPER_AUTO_STEPFUN_KEY_FILE", raising=False)
    root = job_dir(tmp_path)
    install_policy(root)
    calls = []
    runner = runtime(root, calls, engines={"paperlocale": ReviewingEngine(calls, flags=["quantity"])})
    result = runner.run()
    assert result["qa_status"] == "manual_review"
    rows = __import__("paper_auto.ir", fromlist=["read_jsonl"]).read_jsonl(root / "translations.jsonl")
    assert rows[0]["validation_status"] == "manual_review"
    assert json.loads((root / "review-result.json").read_text())["reason"] == "reviewer_not_configured"


def test_runtime_revise_revalidates_and_rerun_does_not_review_twice(tmp_path):
    root = job_dir(tmp_path)
    install_policy(root)
    calls = []
    reviewer = FakeReviewer("revise")
    runner = runtime(root, calls, engines={"paperlocale": ReviewingEngine(calls, flags=["quantity"])})
    runner.reviewer_factory = lambda _runtime: reviewer
    result = runner.run()
    assert result["qa_status"] == "passed"
    assert len(reviewer.calls) == len(calls) == 1
    assert (root / "review-events").is_dir()
    again = runtime(root, calls, engines={"paperlocale": ReviewingEngine(calls, flags=["quantity"])})
    again.reviewer_factory = lambda _runtime: reviewer
    assert again.run()["outputs"] == result["outputs"]
    assert len(reviewer.calls) == len(calls) == 1


def test_review_skips_paragraphs_preserved_without_a_model(tmp_path):
    """A verbatim paragraph was never sent to a model, so there is nothing to review."""
    import hashlib

    from paper_auto.engines.base import EngineContext
    from paper_auto.ir import CanonicalDocument, occurrence_id, segment_id

    root = job_dir(tmp_path)
    install_policy(root)
    make_pdf(root / "prepared.pdf")
    runner = runtime(root, [])
    reviewer = FakeReviewer("reject")
    runner.reviewer_factory = lambda _runtime: reviewer

    document_sha = sha256_file(root / "source.pdf")
    source_text = "×"
    occurrence = occurrence_id(document_sha, [[1, 20.0, 40.0, 78]])
    flags = ["model_unverified", "non_translatable:no_translatable_letters"]
    document = CanonicalDocument(
        document_sha,
        [{"schema_version": "1.0", "document_sha256": document_sha,
          "segment_id": segment_id(source_text), "occurrence_id": occurrence, "kind": "body",
          "source": source_text, "locations": [{"page": 1, "bbox": [20, 25, 250, 55],
                                                "frame_id": occurrence}],
          "protected_objects": [], "font_style": {}, "glossary_version": "1.0"}],
        [{"schema_version": "1.0", "document_sha256": document_sha,
          "segment_id": segment_id(source_text), "occurrence_id": occurrence,
          "target": source_text, "provider": "index", "requested_model": "not_applicable",
          "actual_model": None, "route_reason": "body_preserved",
          "validation_status": "passed", "quality_flags": flags,
          "translation_sha256": hashlib.sha256(source_text.encode()).hexdigest(),
          "updated_at": "2026-12-05T00:00:00+00:00"}],
    )
    context = EngineContext(
        job_id=root.name, source_sha256=document_sha, work_dir=root,
        model_policy="quality", engine_input_sha256=sha256_file(root / "prepared.pdf"),
    )

    reviewed = runner._review(document, context)
    assert reviewer.calls == []
    assert reviewed.translations[0]["quality_flags"] == flags
    assert json.loads((root / "review-result.json").read_text())["status"] == "passed"


def test_review_checkpoint_accepts_bound_upstream_identity(tmp_path):
    root = job_dir(tmp_path)
    install_policy(root)
    calls = []
    runner = runtime(
        root, calls, engines={"paperlocale": ReviewingEngine(calls, flags=["quantity"])}
    )
    reviewer = FakeReviewer("accept")
    runner.reviewer_factory = lambda _runtime: reviewer
    runner.run()
    result_path = root / "review-result.json"
    saved = json.loads(result_path.read_text())
    document = __import__("paper_auto.ir", fromlist=["CanonicalDocument"]).CanonicalDocument.read(
        root, saved["translations"][0]["document_sha256"]
    )
    evidence = saved["translations"][0]["v5_provenance"]["review_evidence"]
    evidence["occurrence_id"] = document.segments[0]["segment_id"]
    write_json(result_path, saved)
    resumed = runtime(root, calls, engines={"paperlocale": ReviewingEngine(calls)})
    from paper_auto.engines.base import EngineContext

    context = EngineContext(
        job_id=root.name,
        source_sha256=sha256_file(root / "source.pdf"),
        work_dir=root,
        model_policy="quality",
        engine_input_sha256=sha256_file(root / "prepared.pdf"),
    )
    assert resumed._review(document, context).translations == saved["translations"]

    evidence["occurrence_id"] = "f" * 64
    from paper_auto.job_runner import _json_sha

    saved["translations_sha256"] = _json_sha(saved["translations"])
    document.translations = saved["translations"]
    write_json(result_path, saved)
    with pytest.raises(JobRunnerError, match="review_checkpoint_occurrence_mismatch"):
        resumed._review(document, context)


def test_runtime_rejected_review_blocks(tmp_path):
    from paper_auto.providers.index import ReviewRejected

    root = job_dir(tmp_path)
    calls = []
    runner = runtime(root, calls, engines={"paperlocale": ReviewingEngine(calls, flags=["quantity"])})
    runner.reviewer_factory = lambda _runtime: FakeReviewer("reject")
    with pytest.raises(ReviewRejected, match="unsafe_revision"):
        runner.run()


def test_runtime_review_resolves_unverified_model_with_evidence(tmp_path):
    root = job_dir(tmp_path)
    calls = []
    reviewer = FakeReviewer("accept")
    runner = runtime(root, calls, engines={"paperlocale": ReviewingEngine(
        calls, target="能量为 12 MeV。", flags=["model_unverified"], actual=None)})
    runner.reviewer_factory = lambda _runtime: reviewer
    result = runner.run()
    assert result["qa_status"] == "passed"
    assert len(reviewer.calls) == 1
    rows = __import__("paper_auto.ir", fromlist=["read_jsonl"]).read_jsonl(root / "translations.jsonl")
    assert rows[0]["actual_model"] == reviewer.model
    assert "model_unverified" not in rows[0]["quality_flags"]


def test_redo_layout_runtime_reuses_passed_translation_without_provider_calls(tmp_path):
    previous_root = job_dir(tmp_path / "previous")
    calls = []
    runtime(previous_root, calls).run()
    root = job_dir(tmp_path / "redo")
    (root / "source.pdf").write_bytes((previous_root / "source.pdf").read_bytes())
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["source_sha256"] = sha256_file(root / "source.pdf")
    manifest.update({"mode": "redo-layout", "model_policy": "primary",
                     "redo_reference": {"job_id": previous_root.name, "run_dir": str(previous_root)}})
    write_json(root / "manifest.json", manifest)
    engine = ReviewingEngine(calls, flags=["should_not_be_reused"])
    engine.source_text = "Native scientific paper body text is long enough to classify."
    runner = runtime(root, calls, engines={"paperlocale": engine})
    runner.provider_factory = lambda *_: pytest.fail("redo-layout constructed a translation provider")
    result = runner.run()
    assert result["qa_status"] == "passed"
    rows = __import__("paper_auto.ir", fromlist=["read_jsonl"]).read_jsonl(root / "translations.jsonl")
    assert rows[0]["route_reason"] == "redo_layout_translation_reused"
    assert rows[0]["quality_flags"] == []
    assert len(calls) == 2
    assert (root / "model-events" / "redo-layout.json").is_file()
    from paper_auto.job_runner import JobRuntime

    resumed = JobRuntime(root, attempt=2, engines={"paperlocale": ReviewingEngine(calls)})
    assert resumed.run()["qa_status"] == "passed"
    assert len(calls) == 2


class TranslatingEngine(ReviewingEngine):
    def run(self, source, work_dir, context, provider, checkpoint):
        from paper_auto.engines.base import RenderedOutputs
        from paper_auto.ir import occurrence_id as make_occurrence_id
        from paper_auto.ir import segment_id

        class Segment:
            id = segment_id("Energy is 12 MeV.")
            source = "Energy is 12 MeV."
            occurrence_id = make_occurrence_id(context.source_sha256, [[1, 20.0, 40.0, 78]])

        translated = provider.translate([Segment()])
        result = super().run(source, work_dir, context, provider, checkpoint)
        result.document.translations[0]["target"] = translated[0].target
        import hashlib

        result.document.translations[0]["translation_sha256"] = hashlib.sha256(
            translated[0].target.encode()).hexdigest()
        result.document.translations[0]["actual_model"] = (
            translated[0].provenance or {}).get("actual_model", "Index-35B")
        result.document.translations[0]["quality_flags"] = list(
            (translated[0].provenance or {}).get("quality_flags") or [])
        result.document.write(work_dir)
        return RenderedOutputs(result.mono, None, result.document, result.qa_report)


def seed_memory(root):
    from paper_auto.ir import segment_id
    from paper_auto.providers.memory import MemoryContext, TranslationMemory

    source_sha = json.loads((root / "manifest.json").read_text())["source_sha256"]
    memory = TranslationMemory(root / "tm")
    memory.upsert(MemoryContext(source_sha), [{
        "segment_id": segment_id("Energy is 12 MeV."), "target": "能量缓存为 12 MeV。", "provider": "index",
        "actual_model": "Index-35B", "validation_status": "passed", "quality_flags": [],
    }])


def test_runtime_tm_passed_hit_skips_upstream(tmp_path):
    root = job_dir(tmp_path)
    calls = []
    delegate = Provider()
    delegate.policy = __import__("paper_auto.providers.index", fromlist=["IndexModelPolicy"]).IndexModelPolicy(
        **POLICY)
    translated = []

    def translate(segments, context=None):
        translated.extend(segments)
        raise AssertionError("upstream called for TM hit")

    delegate.translate = translate
    runner = runtime(root, calls, engines={"paperlocale": TranslatingEngine(calls)})
    seed_memory(root)
    runner.provider_factory = lambda _runtime, context: runner._memory_provider(delegate, context)
    result = runner.run()
    assert result["qa_status"] == "passed"
    assert translated == []
    event = json.loads(next((root / "model-events").glob("*.json")).read_text())
    assert event["occurrences"][0]["status"] == "tm_hit"


def test_redo_translation_runtime_upgrades_degraded_draft_with_preferred(tmp_path):
    from paper_auto.ir import segment_id
    from paper_auto.providers.memory import MemoryContext, TranslationMemory

    previous_root = job_dir(tmp_path / "previous")
    previous_calls = []
    runtime(previous_root, previous_calls).run()
    root = job_dir(tmp_path / "redo")
    (root / "source.pdf").write_bytes((previous_root / "source.pdf").read_bytes())
    manifest = json.loads((root / "manifest.json").read_text())
    source_sha = sha256_file(root / "source.pdf")
    manifest.update({"mode": "redo-translation", "model_policy": "primary", "source_sha256": source_sha,
                     "index_policy": POLICY,
                     "redo_reference": {"job_id": previous_root.name, "run_dir": str(previous_root)}})
    write_json(root / "manifest.json", manifest)
    memory = TranslationMemory(root / "tm")
    memory.upsert(MemoryContext(source_sha), [{
        "segment_id": segment_id("Energy is 12 MeV."), "target": "能量草稿为 9 MeV。",
        "provider": "index", "actual_model": "Index-Translate-9B", "validation_status": "passed",
        "quality_flags": ["degraded_model"],
    }])
    calls = []
    requests = []

    class Delegate:
        policy = __import__("paper_auto.providers.index", fromlist=["IndexModelPolicy"]).IndexModelPolicy(
            **POLICY)

        def close(self):
            pass

        def translate(self, segments, context=None):
            from paper_auto.providers.index import Translation

            requests.extend(segments)
            return [Translation(segment.id, "能量升级为 12 MeV。", {
                "actual_model": self.policy.preferred_model_id, "quality_flags": [],
            }) for segment in segments]

    runner = runtime(root, calls, engines={"paperlocale": TranslatingEngine(calls)})
    runner.memory_factory = lambda *_args: memory
    runner.provider_factory = lambda _runtime, _context: Delegate()
    result = runner.run()
    assert result["qa_status"] == "passed"
    assert len(requests) == len(calls) == 1
    rows = __import__("paper_auto.ir", fromlist=["read_jsonl"]).read_jsonl(root / "translations.jsonl")
    assert rows[0]["actual_model"] == POLICY["preferred_model_id"]
    assert "degraded_model" not in rows[0]["quality_flags"]
