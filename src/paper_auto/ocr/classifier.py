"""Deterministic per-page OCR classification for mixed native/scanned PDFs."""

from dataclasses import dataclass

import fitz


@dataclass(frozen=True)
class PageClass:
    page: int
    kind: str
    printable_characters: int
    replacement_characters: int
    reason: str


def printable_count(text: str) -> int:
    return sum(not char.isspace() and char.isprintable() for char in text)


def _native_cmap_anomaly(text: str) -> bool:
    controls = sum((ord(char) < 32 and char not in "\t\n\r") or 0xE000 <= ord(char) <= 0xF8FF
                   for char in text)
    return bool(controls)


def classify_pages(source) -> list[PageClass]:
    """Native pages need no OCR; broken or sparse pages require review/OCR."""
    classified = []
    with fitz.open(source) as document:
        for page in document:
            text = page.get_text()
            missing_glyph = "\x00" in text or "\ufffd" in text
            printable = printable_count(text)
            replacements = text.count("\ufffd")
            if missing_glyph or replacements or _native_cmap_anomaly(text):
                kind, reason = "review", "replacement_or_cmap_anomaly"
            elif printable >= 20:
                kind, reason = "native", "sufficient_printable_text"
            else:
                kind, reason = "ocr", "insufficient_printable_text"
            classified.append(PageClass(page.number + 1, kind, printable, replacements, reason))
    return classified
