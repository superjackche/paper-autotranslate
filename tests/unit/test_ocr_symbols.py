import pymupdf as fitz
import pytest

from paper_auto.ocr.gateway import add_text_layer
from paper_auto.ocr.text_layer import add_math_text


@pytest.mark.parametrize("symbol", ["ℐ", "✉"])
def test_literal_math_readback(symbol: str) -> None:
    with fitz.open() as doc:
        page = doc.new_page()
        before = page.get_pixmap().samples
        text = f"Test ${symbol}$"
        assert add_math_text(page, fitz.Rect(40, 60, 320, 100), text) == len(text)
        assert text in page.get_text()
        assert page.get_pixmap().samples == before


def test_figure_caption_without_body() -> None:
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        layout = {
            "width": 400, "height": 400,
            "parsing_res_list": [
                {"block_label": "image", "block_bbox": [10, 10, 350, 100]},
                {"block_label": "figure_title", "block_bbox": [10, 110, 350, 150],
                 "block_content": "Figure A"},
            ],
        }
        assert add_text_layer(page, layout) == 8
        assert "Figure A" in page.get_text()
