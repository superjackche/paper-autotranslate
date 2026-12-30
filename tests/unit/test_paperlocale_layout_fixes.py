from __future__ import annotations

import sys
from pathlib import Path

VENDOR_SRC = Path(__file__).resolve().parents[2] / "vendor" / "paperlocale" / "0.8.20" / "src"
if str(VENDOR_SRC) not in sys.path:
    sys.path.insert(0, str(VENDOR_SRC))

from paperlocale.source_layout import _split_inline_bold_run_in_heading  # noqa: E402
from paperlocale.source_word_boundaries import has_word_gap  # noqa: E402


def _make_span(text: str, *, font: str, size: float, flags: int, x0: float, y0: float, x1: float, y1: float, origin_y: float) -> dict:
    n = max(len(text), 1)
    step = (x1 - x0) / n
    chars = [
        {
            "c": ch,
            "bbox": [x0 + i * step, y0, x0 + (i + 1) * step, y1],
            "origin": [x0 + i * step, origin_y],
        }
        for i, ch in enumerate(text)
    ]
    return {
        "font": font,
        "size": size,
        "flags": flags,
        "bbox": [x0, y0, x1, y1],
        "origin": [x0, origin_y],
        "chars": chars,
    }


def test_has_word_gap_separates_prose_word_from_distant_fraction_numerator() -> None:
    prev_line = {
        "spans": [
            _make_span(
                "we scale the dot products by",
                font="NimbusRomNo9L-Regu",
                size=9.96,
                flags=4,
                x0=222.84,
                y0=605.44,
                x1=437.04,
                y1=615.40,
                origin_y=613.00,
            )
        ]
    }
    numerator_line = {
        "spans": [
            _make_span(
                "1",
                font="CMR7",
                size=6.97,
                flags=4,
                x0=446.27,
                y0=603.62,
                x1=450.24,
                y1=610.60,
                origin_y=609.07,
            )
        ]
    }
    assert has_word_gap(prev_line, numerator_line, after_exponent=True) is True


def test_has_word_gap_keeps_tight_superscript_attached() -> None:
    prev_line = {
        "spans": [
            _make_span(
                "gradients",
                font="NimbusRomNo9L-Regu",
                size=9.96,
                flags=4,
                x0=108.0,
                y0=605.44,
                x1=210.78,
                y1=615.40,
                origin_y=613.00,
            )
        ]
    }
    sup_line = {
        "spans": [
            _make_span(
                "4",
                font="NimbusRomNo9L-Regu",
                size=6.97,
                flags=5,
                x0=213.27,
                y0=604.09,
                x1=216.76,
                y1=611.07,
                origin_y=609.38,
            )
        ]
    }
    assert has_word_gap(prev_line, sup_line, after_exponent=True) is False


def test_split_inline_bold_run_in_heading_preserves_latex_paragraph_heading() -> None:
    heading_span = _make_span(
        "Label Smoothing",
        font="NimbusRomNo9L-Medi",
        size=10.06,
        flags=20,
        x0=108.0,
        y0=331.21,
        x1=182.47,
        y1=341.27,
        origin_y=338.93,
    )
    body_span_1 = _make_span(
        "During training, we employed label smoothing.",
        font="NimbusRomNo9L-Regu",
        size=10.06,
        flags=4,
        x0=192.43,
        y0=331.30,
        x1=504.0,
        y1=341.36,
        origin_y=338.93,
    )
    body_span_2 = _make_span(
        "This hurts perplexity but improves accuracy.",
        font="NimbusRomNo9L-Regu",
        size=9.96,
        flags=4,
        x0=108.0,
        y0=342.28,
        x1=491.70,
        y1=352.24,
        origin_y=349.84,
    )
    native = {
        "type": 0,
        "bbox": [108.0, 331.21, 504.0, 352.24],
        "lines": [
            {"dir": (1.0, 0.0), "bbox": [108.0, 331.21, 182.47, 341.27], "spans": [heading_span]},
            {"dir": (1.0, 0.0), "bbox": [192.43, 331.30, 504.0, 341.36], "spans": [body_span_1]},
            {"dir": (1.0, 0.0), "bbox": [108.0, 342.28, 491.70, 352.24], "spans": [body_span_2]},
        ],
    }
    pieces = _split_inline_bold_run_in_heading(native)
    assert len(pieces) == 2
    assert len(pieces[0]["lines"]) == 1
    assert pieces[0]["bbox"] == [108.0, 331.21, 182.47, 341.27]
    assert len(pieces[1]["lines"]) == 2
    assert pieces[1]["lines"][0]["bbox"] == [192.43, 331.30, 504.0, 341.36]


def test_split_inline_bold_run_in_heading_skips_table_caption() -> None:
    caption_label = _make_span(
        "Table 1:",
        font="NimbusRomNo9L-Medi",
        size=10.0,
        flags=20,
        x0=108.0,
        y0=100.0,
        x1=145.0,
        y1=110.0,
        origin_y=108.0,
    )
    caption_body = _make_span(
        "Maximum path lengths.",
        font="NimbusRomNo9L-Regu",
        size=10.0,
        flags=4,
        x0=155.0,
        y0=100.0,
        x1=400.0,
        y1=110.0,
        origin_y=108.0,
    )
    native = {
        "type": 0,
        "bbox": [108.0, 100.0, 400.0, 110.0],
        "lines": [
            {"dir": (1.0, 0.0), "bbox": [108.0, 100.0, 145.0, 110.0], "spans": [caption_label]},
            {"dir": (1.0, 0.0), "bbox": [155.0, 100.0, 400.0, 110.0], "spans": [caption_body]},
        ],
    }
    pieces = _split_inline_bold_run_in_heading(native)
    assert len(pieces) == 1
