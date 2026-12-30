"""Translate selectable rotated labels while preserving the original chart pixels."""
from __future__ import annotations

import re
from pathlib import Path

import pymupdf as fitz


def rotated_lines(page):
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            dx, dy = line["dir"]
            if abs(dx) > 0.001 or abs(abs(dy) - 1) > 0.001:
                continue
            text = "".join(span["text"] for span in line["spans"]).strip()
            if not re.search(r"[A-Za-z]{2}", text) or "arXiv:" in text:
                continue
            yield line, text, line["spans"][0], 90 if dy < 0 else 270


def axis_size(available, text, original_size, font):
    advance = font.ascender - font.descender
    advance = advance if advance > 0 else 1.2
    height_per_em = advance - font.descender
    size = min(original_size, available.height / max(font.text_length(text, fontsize=1), 1e-9),
               available.width / max(height_per_em, 1e-9))
    return size if size == original_size else size * 0.999


def translate_rotated_labels(path: str | Path, source, translations: dict[str, str],
                             font_file: str | Path | None = None) -> int:
    """Redact only original rotated text and write fitted translated text in its box."""
    path = Path(path)
    font_buffer = None
    font_name = "helv"
    if font_file:
        font_buffer = Path(font_file).read_bytes()
        font_name = "PaperRotated"
    else:
        font = fitz.Font("helv")
    if font_buffer is None:
        font = fitz.Font(font_name)
    changed = 0
    pdf = fitz.open(path)
    try:
        if len(pdf) != len(source):
            raise ValueError("rotated label page count mismatch")
        for index, original in enumerate(source):
            page = pdf[index]
            additions = []
            for line, text, span, rotate in rotated_lines(original):
                if text not in translations:
                    raise ValueError(f"missing rotated label translation: {text}")
                rect = fitz.Rect(line["bbox"])
                page.add_redact_annot(rect, fill=False, cross_out=False)
                additions.append((rect, translations[text], span, rotate))
            if not additions:
                continue
            page.apply_redactions(images=0, graphics=0, text=0)
            for rect, text, span, rotate in additions:
                kwargs = {"fontbuffer": font_buffer} if font_buffer is not None else {}
                page.insert_font(fontname=font_name, **kwargs)
                available = rect + (-1, -0.5, 1, 0.5)
                size = axis_size(available, text, span["size"], font)
                if page.insert_textbox(available, text, fontsize=size, fontname=font_name,
                                       color=fitz.sRGB_to_pdf(span["color"]), rotate=rotate,
                                       align=1) < 0:
                    raise ValueError("rotated translation does not fit its label box")
                changed += 1
        temporary = path.with_suffix(".rotated.pdf")
        pdf.save(temporary, garbage=4, deflate=True)
        pdf.close()
        temporary.replace(path)
    finally:
        if not pdf.is_closed:
            pdf.close()
    return changed
