from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from paper_auto.models import Base


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def build_pdf(path: Path, width=300, height=400, text="Source text"):
    import fitz
    with fitz.open() as document:
        page = document.new_page(width=width, height=height)
        if text:
            page.insert_text((30, 60), text, fontsize=12)
        document.save(path)


def manifest_for(root: Path, **values):
    from paper_auto.ir import artifact_record
    source = root / "source.pdf"
    build_pdf(source)
    return {
        "schema_version": "1.0", "source_sha256": __import__("hashlib").sha256(
            source.read_bytes()).hexdigest(),
        "engine": "paperlocale", "model_policy": {}, "ocr_models": {},
        "artifacts": [artifact_record(root, "source.pdf")], **values,
    }


def canonical_rows(source="Energy is 12 MeV.", target="能量为 12 MeV。"):
    import hashlib

    from paper_auto.ir import occurrence_id, segment_id
    document_sha = "a" * 64
    occurrence = occurrence_id(document_sha, [[1, 10.0, 20.0, 65]])
    segment = {
        "schema_version": "1.0", "document_sha256": document_sha,
        "segment_id": segment_id(source), "occurrence_id": occurrence, "kind": "body",
        "source": source, "locations": [{"page": 1, "bbox": [0, 0, 100, 20], "frame_id": occurrence}],
        "protected_objects": [], "font_style": {}, "glossary_version": "",
    }
    translation = {
        "schema_version": "1.0", "document_sha256": document_sha,
        "occurrence_id": occurrence, "segment_id": segment_id(source), "target": target,
        "provider": "index", "requested_model": "Index-35B", "actual_model": "Index-35B",
        "route_reason": "primary", "validation_status": "passed", "quality_flags": [],
        "translation_sha256": hashlib.sha256(target.encode()).hexdigest(), "updated_at": "now",
    }
    return [segment], [translation]


def write_ir(root: Path, segments, translations):
    from paper_auto.ir import write_jsonl
    write_jsonl(root / "segments.jsonl", segments)
    write_jsonl(root / "translations.jsonl", translations)




