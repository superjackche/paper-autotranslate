from pathlib import Path

import pymupdf as fitz
import pytest

from paper_auto.postprocess.dual import DualGeometryError, build_dual_pdf


def make_pdf(path, text, link=False, internal=False, width=300, height=400):
    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    page.insert_text((30, 50), text)
    if link:
        if internal:
            page.insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(30, 40, 100, 55),
                              "page": 0, "to": fitz.Point(30, 50)})
        else:
            page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(30, 40, 100, 55),
                              "uri": "https://example.org/paper"})
    doc.save(path)
    doc.close()


def test_dual_geometry_and_external_internal_link_readback(tmp_path):
    source, translated, output = tmp_path / "s.pdf", tmp_path / "t.pdf", tmp_path / "d.pdf"
    make_pdf(source, "source", link=True)
    make_pdf(translated, "target", link=True)
    result = build_dual_pdf(source, translated, output)
    assert result["links_verified"]
    with fitz.open(output) as pdf:
        assert len(pdf) == 1
        assert pdf[0].rect.width == 600
        links = pdf[0].get_links()
        assert len(links) == 2
        assert [link["uri"] for link in links] == ["https://example.org/paper"] * 2
        assert pdf[0].get_text().count("source") == 1
    make_pdf(source, "source", link=True, internal=True)
    make_pdf(translated, "target")
    build_dual_pdf(source, translated, output)
    with fitz.open(output) as pdf:
        goto = pdf[0].get_links()[0]
        assert goto["kind"] == fitz.LINK_GOTO
        assert goto["to"] == fitz.Point(30, 50)
    make_pdf(translated, "target", link=True, internal=True)
    build_dual_pdf(source, translated, output)
    with fitz.open(output) as pdf:
        gotos = [link for link in pdf[0].get_links() if link["kind"] == fitz.LINK_GOTO]
        assert len(gotos) == 2
        assert gotos[0]["to"] == fitz.Point(30, 50)
        assert gotos[1]["to"] == fitz.Point(330, 50)


def test_resolved_named_link_becomes_internal_destination():
    from paper_auto.postprocess.links import link_destination

    link = {"kind": fitz.LINK_NAMED, "from": fitz.Rect(30, 40, 100, 55),
            "page": 2, "to": fitz.Point(30, 50), "nameddest": "citation"}
    assert link_destination(link, page_widths=[300, 300, 300]) == {
        "kind": fitz.LINK_GOTO, "from": fitz.Rect(30, 40, 100, 55),
        "page": 2, "to": fitz.Point(330, 50)}
    link["to"] = None
    assert link_destination(link) is None


def _make_launch_pdf(path: Path, target: str) -> None:
    with fitz.open() as doc:
        page = doc.new_page(width=300, height=400)
        page.insert_text((30, 50), "source")
        # PyMuPDF classifies a URI with leading whitespace as LINK_LAUNCH even
        # though the stored action is /URI. This occurs in real source PDFs.
        page.insert_link({"from": fitz.Rect(30, 40, 100, 55),
                          "kind": fitz.LINK_URI, "uri": target})
        doc.save(path)
    with fitz.open(path) as doc:
        assert doc[0].get_links()[0]["kind"] == fitz.LINK_LAUNCH


def test_dual_preserves_launch_file_and_repairs_url_launch(tmp_path):
    source = tmp_path / "s.pdf"
    translated = tmp_path / "t.pdf"
    output = tmp_path / "d.pdf"
    _make_launch_pdf(source, " https://example.org/paper")
    with fitz.open() as doc:
        page = doc.new_page(width=300, height=400)
        page.insert_text((30, 50), "target")
        page.insert_link({"kind": fitz.LINK_LAUNCH, "from": fitz.Rect(30, 40, 100, 55),
                          "file": "attachment.pdf"})
        doc.save(translated)
    result = build_dual_pdf(source, translated, output)
    assert result["links_verified"]
    with fitz.open(output) as pdf:
        left = [link for link in pdf[0].get_links() if link["from"].x0 < 300]
        right = [link for link in pdf[0].get_links() if link["from"].x0 >= 300]
        assert len(left) == 1
        assert left[0]["kind"] == fitz.LINK_URI
        assert left[0]["uri"] == "https://example.org/paper"
        assert len(right) == 1
        assert right[0]["kind"] == fitz.LINK_GOTOR
        assert right[0]["file"] == "attachment.pdf"


@pytest.mark.parametrize("target", ["attachment%2Epdf", "folder/my file.pdf"])
def test_dual_preserves_exact_literal_file_target(tmp_path, target):
    from paper_auto.postprocess.links import raw_file_target

    source = tmp_path / "s.pdf"
    translated = tmp_path / "t.pdf"
    output = tmp_path / "d.pdf"
    for path, text in ((source, "source"), (translated, "target")):
        with fitz.open() as doc:
            page = doc.new_page(width=300, height=400)
            page.insert_text((30, 50), text)
            page.insert_link({"kind": fitz.LINK_LAUNCH, "from": fitz.Rect(30, 40, 100, 55),
                              "file": target})
            doc.save(path)
    build_dual_pdf(source, translated, output)
    with fitz.open(output) as pdf:
        links = sorted(pdf[0].get_links(), key=lambda link: link["from"].x0)
        assert len(links) == 2
        assert [raw_file_target(pdf, link) for link in links] == [target, target]


def test_dual_rejects_changed_launch_file_target(tmp_path):
    from paper_auto.postprocess.dual import _verify_links

    link = {"kind": fitz.LINK_LAUNCH, "from": fitz.Rect(30, 40, 100, 55),
            "file": "attachment.pdf"}
    actual = [{**link, "kind": fitz.LINK_GOTOR, "file": "other.pdf"}]
    with pytest.raises(DualGeometryError, match="destination"):
        _verify_links([link], actual)


def test_dual_inserts_internal_links_after_all_target_pages_exist(tmp_path):
    source, translated, output = tmp_path / "s.pdf", tmp_path / "t.pdf", tmp_path / "d.pdf"
    for path, text in ((source, "source"), (translated, "target")):
        with fitz.open() as doc:
            first = doc.new_page(width=300, height=400)
            second = doc.new_page(width=300, height=400)
            first = doc[0]
            first.insert_text((30, 50), text)
            first.insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(30, 40, 100, 55),
                               "page": 1, "to": fitz.Point(30, 50)})
            second.insert_text((30, 50), "destination")
            doc.save(path)
    build_dual_pdf(source, translated, output)
    with fitz.open(output) as pdf:
        links = pdf[0].get_links()
        assert len(links) == 2
        left = min(links, key=lambda link: link["from"].x0)
        right = max(links, key=lambda link: link["from"].x0)
        assert left["kind"] == right["kind"] == fitz.LINK_GOTO
        assert left["page"] == 1
        assert right["page"] == 1
        assert left["to"] == fitz.Point(30, 50)
        assert right["to"] == fitz.Point(330, 50)


def test_dual_rejects_geometry_mismatch_and_never_rasters(tmp_path):
    source, translated, output = tmp_path / "s.pdf", tmp_path / "t.pdf", tmp_path / "d.pdf"
    make_pdf(source, "source")
    make_pdf(translated, "target", height=401)
    with pytest.raises(DualGeometryError, match="geometry"):
        build_dual_pdf(source, translated, output)
    make_pdf(translated, "target")
    build_dual_pdf(source, translated, output)
    with fitz.open(output) as pdf:
        assert pdf[0].get_images() == []
