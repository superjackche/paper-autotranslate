from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

import pytest

from tools import run_regression as regression
from tools import select_regression_corpus as selection


def _entry(tmp_path: Path, number: int, category: str = "math") -> dict:
    path = tmp_path / f"{category}-{number}.pdf"
    path.write_bytes(f"private synthetic payload {number}".encode())
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "category": category, "title": f"Private title {number}", "key": f"KEY{number}"}


def test_quota_refusal_does_not_silently_return_short_corpus(tmp_path):
    records = [_entry(tmp_path, index) for index in range(3)]
    with pytest.raises(selection.CorpusError, match="quota"):
        selection.select_corpus(records, quotas={"math": 10})


def test_sha_ordering_and_redaction(tmp_path):
    records = [_entry(tmp_path, number) for number in range(3)]
    records[0]["title"] = "DO NOT LEAK"
    selected = selection.select_corpus(records, quotas={"math": 2})
    assert [row["sha256"] for row in selected] == sorted(row["sha256"] for row in records)[:2]
    assert all(set(row) == {"sha256", "path", "category", "supplemental"} for row in selected)
    encoded = json.dumps(selected)
    assert "DO NOT LEAK" not in encoded and "KEY" not in encoded


def test_supplement_only_fills_remaining_quota(tmp_path):
    private = _entry(tmp_path, 1)
    supplement = _entry(tmp_path, 2)
    supplement["supplemental"] = True
    records = selection.load_candidates([])
    records = [private, supplement]
    selected = selection.select_corpus(records, quotas={"math": 2})
    assert len(selected) == 2 and sum(row["supplemental"] for row in selected) == 1


def _document(category="math", *, recovery=1.0, coverage=(2, 2), quantities=(3, 3),
              images=0, blank=0, overlap=0, degradation=0, rss=1024,
              ratio=1.0, mono=True, dual=True) -> regression.DocumentResult:
    eligible, translated = coverage
    expected, matched = quantities
    digest = hashlib.sha256(category.encode()).hexdigest()
    return regression.DocumentResult(
        source_sha256=digest, category=category,
        engine_seconds=ratio, peak_rss_bytes=rss,
        report={"status": "passed", "coverage": {"eligible": eligible, "translated": translated},
                "quantities": {"expected": expected, "matched": matched},
                "mono_pages_match": mono}, links_ok=True, images_missing=images,
        vectors_missing=0, unexpected_blank=blank, severe_overlap=overlap,
        unrecorded_degradation=degradation, source_mutated=False, recovery_ratio=recovery,
        dual_geometry_ok=dual)


def test_gate_arithmetic_and_baseline_ratios():
    document = _document(ratio=1.2)
    documents = _fifty_documents()
    documents[0] = document
    good = document
    baseline = _fifty_baseline(documents)
    result = regression.evaluate_acceptance(documents, baseline)
    assert result["status"] == "passed"
    assert result["gates"]["median_engine_time_lte_120pct_v4"]["detail"]["compared_documents"] == 50
    failures = [{"coverage": (2, 1)}, {"quantities": (3, 2)}, {"recovery": .9},
                {"images": 1}, {"blank": 1}, {"overlap": 1}, {"degradation": 1},
                {"dual": False}, {"mono": False}, {"rss": regression.MAX_PEAK_RSS_BYTES + 1}]
    for kwargs in failures:
        changed = list(documents)
        changed[0] = _document(**kwargs)
        failed = regression.evaluate_acceptance(changed, baseline)
        assert failed["status"] == "failed"
    changed = list(documents)
    changed[0] = _document(ratio=1.2001)
    slow = regression.evaluate_acceptance(changed, baseline)
    assert slow["gates"]["median_engine_time_lte_120pct_v4"]["passed"] is True
    assert regression.evaluate_acceptance(documents, None)["status"] == "failed"
    slow_documents = [dataclasses.replace(document, engine_seconds=1.2001)
                      for document in _fifty_documents()]
    slow_baseline = _fifty_baseline(slow_documents)
    assert regression.evaluate_acceptance(slow_documents, slow_baseline)["gates"][
        "median_engine_time_lte_120pct_v4"]["passed"] is False
    mutated = list(documents)
    mutated[0] = good
    object.__setattr__(mutated[0], "source_mutated", True)
    assert regression.evaluate_acceptance(mutated, baseline)["status"] == "failed"


def _corpus(tmp_path: Path, *, duplicate: bool = False) -> Path:
    entries = []
    number = 0
    for category, count in selection.QUOTAS.items():
        for _ in range(count):
            record = _entry(tmp_path, number, category)
            entries.append({"sha256": record["sha256"], "path": record["path"],
                            "category": category})
            number += 1
    if duplicate:
        entries[-1]["sha256"] = entries[0]["sha256"]
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps({"documents": entries}))
    return corpus


def _fifty_documents() -> list[regression.DocumentResult]:
    documents = []
    pairs = ((category, count) for category, count in selection.QUOTAS.items() for _ in range(count))
    for index, (category, _) in enumerate(pairs, 1):
        document = _document(category=category, recovery=1.0, ratio=1.0)
        object.__setattr__(document, "source_sha256", hashlib.sha256(str(index).encode()).hexdigest())
        documents.append(document)
    return documents


def _fifty_baseline(documents: list[regression.DocumentResult]) -> list[dict]:
    return [{"source_sha256": document.source_sha256, "engine_seconds": 1.0}
            for document in documents]


def test_corpus_rejects_duplicate_selected_sha_before_runner(tmp_path):
    corpus = _corpus(tmp_path, duplicate=True)
    calls = []
    with pytest.raises(ValueError, match="unique source SHA"):
        regression.run_corpus(corpus, tmp_path / "out", lambda *args: calls.append(args))
    assert calls == []


@pytest.mark.parametrize("ratio", [None, "1.0", True, float("nan"), float("inf"), -0.1, 1.1])
def test_corpus_rejects_missing_or_malformed_recovery_ratio(tmp_path, monkeypatch, ratio):
    corpus = _corpus(tmp_path)
    monkeypatch.setattr(regression, "measure_document",
                        lambda root, digest, category, **kwargs: _document(category, ratio=kwargs["engine_seconds"]))
    result = {"job_dir": tmp_path, "engine_seconds": 1.0, "peak_rss_bytes": 100}
    if ratio is not None:
        result["recovery_ratio"] = ratio
    with pytest.raises(ValueError, match="recovery_ratio"):
        regression.run_corpus(corpus, tmp_path / "out", lambda *args: result)


def test_acceptance_requires_fifty_unique_documents(tmp_path):
    documents = _fifty_documents()
    baseline = _fifty_baseline(documents)
    assert regression.evaluate_acceptance(documents, baseline)["status"] == "passed"
    assert regression.evaluate_acceptance(documents[:49], baseline[:49])["status"] == "failed"
    documents[-1] = documents[0]
    result = regression.evaluate_acceptance(documents, baseline)
    assert result["gates"]["selected_documents_50_unique"]["passed"] is False
    assert result["status"] == "failed"


def test_acceptance_rejects_partial_duplicate_and_invalid_baselines():
    documents = _fifty_documents()
    baseline = _fifty_baseline(documents)
    cases = [baseline[:-1], baseline + [baseline[0]], [], None]
    for elapsed in (0, -1, float("nan"), float("inf"), "1.0", True):
        changed = [dict(row) for row in baseline]
        changed[0]["engine_seconds"] = elapsed
        cases.append(changed)
    for candidate in cases:
        result = regression.evaluate_acceptance(documents, candidate)
        assert result["status"] == "failed"
        assert result["gates"]["median_engine_time_lte_120pct_v4"]["passed"] is False


def test_synthetic_driver_fake_runner_and_private_reports(tmp_path, monkeypatch):
    docs, acceptance = regression.run_synthetic(tmp_path / "synthetic")
    assert len(docs) == 8
    assert {doc.category for doc in docs} == regression.SYNTHETIC_CASES
    assert all(doc.report["status"] == "passed" for doc in docs)
    assert all(doc.dual_geometry_ok for doc in docs)
    aggregate = regression.redact_aggregate(docs, acceptance)
    assert all(set(row) == {"source_sha256", "category", "engine_seconds", "peak_rss_bytes", "qa_status"}
               for row in aggregate["documents"])
    assert "/home/" not in json.dumps(aggregate)
    assert "title" not in json.dumps(aggregate)

    # A fake runner exercises the real corpus measurement path without an engine.
    calls = []

    def fake_runner(source_path: Path, entry):
        calls.append(entry)
        case = entry["category"]
        root = tmp_path / "fake-jobs" / case
        regression._synthetic_pdf(root / "source.pdf", case)
        return {"job_dir": root, "engine_seconds": .1, "peak_rss_bytes": 100, "recovery_ratio": 1.0}

    # Monkeypatch the expensive measurement stage only; runner dispatch and corpus
    # identity/hash validation remain real.
    measured = []

    def fake_measure(root, digest, category, **kwargs):
        measured.append((digest, category))
        return _document(category, ratio=kwargs["engine_seconds"])

    monkeypatch.setattr(regression, "measure_document", fake_measure)
    corpus = _corpus(tmp_path)
    docs, _ = regression.run_corpus(corpus, tmp_path / "corpus-output", fake_runner)
    assert len(docs) == len(measured) == len(calls) == 50
    assert acceptance["status"] == "passed"


def _comparison(root: Path, page_number: int, width=1224, height=1584) -> Path:
    from PIL import Image

    directory = root / "qa" / "comparisons"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"page-{page_number:03d}.png"
    Image.new("RGB", (width, height), "white").save(path)
    return path


def _link_pdf(path: Path, text: str, *, shift: float = 0, width=300) -> None:
    import pymupdf as fitz

    with fitz.open() as document:
        page = document.new_page(width=width, height=400)
        page.insert_text((30 + shift, 50), text)
        page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(30 + shift, 40, 100 + shift, 55),
                          "uri": "https://example.org/paper"})
        document.save(path)


def test_measurement_detects_link_destination_and_hotspot_mismatch(tmp_path):
    source, mono, dual = (tmp_path / name for name in ("source.pdf", "mono.pdf", "dual.pdf"))
    _link_pdf(source, "source")
    _link_pdf(mono, "target")
    regression.build_dual_pdf(source, mono, dual)
    assert regression._verify_links(source, mono, dual)[0]
    import pymupdf as fitz

    with fitz.open(dual) as document:
        page = document[0]
        page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(30, 40, 100, 55),
                          "uri": "https://example.org/wrong"})
        document.saveIncr()
    ok, errors = regression._verify_links(source, mono, dual)
    assert not ok and any("unexpected_link_hotspot" in error for error in errors)

    regression.build_dual_pdf(source, mono, dual)
    with fitz.open(dual) as document:
        document[0].insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(330, 100, 400, 115),
                                 "uri": "https://example.org/paper"})
        document.saveIncr()
    ok, errors = regression._verify_links(source, mono, dual)
    assert not ok and any("unexpected_link_hotspot" in error for error in errors)


def test_measurement_accepts_serialized_attachment_launch_target(tmp_path):
    import pymupdf as fitz

    source, mono, dual = (tmp_path / name for name in ("source.pdf", "mono.pdf", "dual.pdf"))
    for path, text in ((source, "source"), (mono, "target")):
        with fitz.open() as document:
            page = document.new_page(width=300, height=400)
            page.insert_text((30, 50), text)
            page.insert_link({"kind": fitz.LINK_LAUNCH, "from": fitz.Rect(30, 40, 100, 55),
                              "file": "attachment.pdf"})
            document.save(path)
    regression.build_dual_pdf(source, mono, dual)
    ok, errors = regression._verify_links(source, mono, dual)
    assert ok and errors == []


def test_measurement_rejects_changed_raw_attachment_target(tmp_path):
    import pymupdf as fitz

    source, mono, dual = (tmp_path / name for name in ("source.pdf", "mono.pdf", "dual.pdf"))
    for path, text in ((source, "source"), (mono, "target")):
        with fitz.open() as document:
            page = document.new_page(width=300, height=400)
            page.insert_text((30, 50), text)
            page.insert_link({"kind": fitz.LINK_LAUNCH, "from": fitz.Rect(30, 40, 100, 55),
                              "file": "attachment%2Epdf"})
            document.save(path)
    regression.build_dual_pdf(source, mono, dual)
    assert regression._verify_links(source, mono, dual)[0]
    with fitz.open(dual) as document:
        right = max(document[0].get_links(), key=lambda link: link["from"].x0)
        document.xref_set_key(right["xref"], "A/F/UF", "(attachment.pdf)")
        document.xref_set_key(right["xref"], "A/F/F", "(attachment.pdf)")
        document.saveIncr()
    ok, errors = regression._verify_links(source, mono, dual)
    assert not ok
    assert any("link_destination_or_hotspot_mismatch" in error for error in errors)


def test_measurement_rejects_unsupported_actual_link(tmp_path, monkeypatch):
    source, mono, dual = (tmp_path / name for name in ("source.pdf", "mono.pdf", "dual.pdf"))
    _link_pdf(source, "source")
    _link_pdf(mono, "target")
    regression.build_dual_pdf(source, mono, dual)
    import pymupdf as fitz

    with fitz.open(dual) as document:
        document[0].insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(30, 40, 100, 55),
                                 "uri": "https://example.org/unsupported"})
        document.saveIncr()
    import paper_auto.postprocess.links as links

    real = links.link_destination
    monkeypatch.setattr(links, "link_destination", lambda link, *args, **kwargs: None if
                        link.get("uri") == "https://example.org/unsupported" else
                        real(link, *args, **kwargs))
    ok, errors = regression._verify_links(source, mono, dual)
    assert not ok and any("unresolved_actual_link" in error for error in errors)


def test_measurement_resolves_named_link_destination(tmp_path):
    import pymupdf as fitz

    source, mono, dual = (tmp_path / name for name in ("source.pdf", "mono.pdf", "dual.pdf"))
    _link_pdf(source, "source")
    _link_pdf(mono, "target")
    with fitz.open(source) as document:
        page = document[0]
        page.insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(30, 40, 100, 55),
                          "page": 0, "to": fitz.Point(30, 50)})
        document.saveIncr()
    regression.build_dual_pdf(source, mono, dual)
    ok, errors = regression._verify_links(source, mono, dual)
    assert ok and errors == []


@pytest.mark.parametrize("damage", ["missing", "wrong-number", "empty", "dimensions", "geometry"])
def test_comparison_evidence_validation(tmp_path, damage):
    import pymupdf as fitz

    source, mono = tmp_path / "source.pdf", tmp_path / "mono.pdf"
    for path, text in ((source, "source"), (mono, "target")):
        with fitz.open() as document:
            document.new_page(width=300, height=400).insert_text((30, 50), text)
            document.save(path)
    path = _comparison(tmp_path, 1)
    if damage == "missing":
        path.unlink()
    elif damage == "wrong-number":
        path.rename(tmp_path / "qa" / "comparisons" / "page-002.png")
    elif damage == "empty":
        path.write_bytes(b"")
    elif damage == "dimensions":
        _comparison(tmp_path, 1, width=100, height=100)
    else:
        _comparison(tmp_path, 1, width=1000, height=1000)
    ok, errors = regression._validate_comparison_evidence(tmp_path, source, mono)
    assert not ok and errors


def test_corpus_detects_original_source_mutation_after_runner(tmp_path, monkeypatch):
    corpus = _corpus(tmp_path)
    monkeypatch.setattr(regression, "measure_document",
                        lambda root, digest, category, **kwargs: _document(category, ratio=kwargs["engine_seconds"]))

    def mutate(source_path, entry):
        source_path.write_bytes(b"mutated")
        return {"job_dir": tmp_path, "engine_seconds": 1.0, "peak_rss_bytes": 100,
                "recovery_ratio": 1.0}

    with pytest.raises(ValueError, match="original selected source SHA changed"):
        regression.run_corpus(corpus, tmp_path / "out", mutate)
