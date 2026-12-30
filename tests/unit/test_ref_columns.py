from pathlib import Path
import pymupdf as fitz

from paper_auto.engines.babeldoc import reference_region, verify_reference_pdf


def test_centered_right_heading_covers_full_column(tmp_path: Path) -> None:
    path = tmp_path / "two.pdf"
    with fitz.open() as pdf:
        p = pdf.new_page(width=612, height=792)
        p.insert_text((410, 145), "References")
        p.insert_text((50, 165), "Body in left column.")
        p.insert_text((312, 165), "First citation begins left of the heading.")
        pdf.save(path)
    region = reference_region(path)
    assert len(region.entries) == 2
    assert region.entries[-1].text.startswith("First citation")
    verify_reference_pdf(path, path, region)


def test_full_width_below_columns(tmp_path: Path) -> None:
    path = tmp_path / "wide.pdf"
    with fitz.open() as pdf:
        p = pdf.new_page(width=612, height=792)
        for x in [50, 325]:
            for n in range(8):
                p.insert_text((x, 90 + n * 15), "Body text")
        p.insert_text((50, 300), "References")
        for n in range(3):
            p.insert_text((50, 330 + n * 15), "A very long citation " * 5)
        pdf.save(path)
    region = reference_region(path)
    assert len(region.entries) == 4
    verify_reference_pdf(path, path, region)
