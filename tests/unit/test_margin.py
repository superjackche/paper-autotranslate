from pathlib import Path

import pymupdf as fitz
import pytest
from paper_auto.postprocess.dual import build_dual_pdf


@pytest.mark.parametrize("uri", ["https://example.org/x", "https://example.org/x)"])
def test_margin_annotation(tmp_path: Path, uri: str) -> None:
    original = tmp_path / "source.pdf"
    output = tmp_path / "dual.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=300, height=400)
        page.insert_text((50, 50), "Body")
        page.insert_link(dict(kind=fitz.LINK_URI, uri="https://example.org",
                              **{"from": fitz.Rect(-1, 70, 1, 72)}))
        page = doc.reload_page(page)
        doc.xref_set_key(page.get_links()[0]["xref"], "A/URI", fitz.get_pdf_str(uri))
        doc.save(original)
    build_dual_pdf(original, original, output)
    with fitz.open(output) as pdf:
        assert [link["uri"] for link in pdf[0].get_links()] == [uri, uri]
