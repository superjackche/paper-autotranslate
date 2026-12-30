"""Lossless side-by-side bilingual PDF construction with link readback verification."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pymupdf as fitz

from .links import link_destination, raw_file_target


class DualGeometryError(ValueError):
    pass


def _geometry(page) -> tuple[tuple[float, ...], tuple[float, ...], int]:
    crop = tuple(round(value, 4) for value in page.cropbox)
    media = tuple(round(value, 4) for value in page.mediabox)
    return media, crop, page.rotation


def _verify_links(expected: list[dict], actual: list[dict]) -> None:
    remaining = list(actual)
    for link in expected:
        found = None
        for candidate in remaining:
            if link.get("kind") == fitz.LINK_LAUNCH:
                if candidate.get("kind") not in {fitz.LINK_LAUNCH, fitz.LINK_GOTOR}:
                    continue
                if link.get("file") != candidate.get("file"):
                    continue
            elif candidate.get("kind") != link.get("kind"):
                continue
            if abs(candidate["from"].x0 - link["from"].x0) > 0.02 or abs(
                    candidate["from"].y0 - link["from"].y0) > 0.02 or abs(
                    candidate["from"].x1 - link["from"].x1) > 0.02 or abs(
                    candidate["from"].y1 - link["from"].y1) > 0.02:
                continue
            if link.get("kind") == fitz.LINK_URI and candidate.get("uri") != link.get("uri"):
                continue
            if link.get("kind") == fitz.LINK_GOTO:
                if candidate.get("page") != link.get("page") or not isinstance(
                        candidate.get("to"), fitz.Point) or not isinstance(link.get("to"), fitz.Point):
                    continue
                if abs(candidate["to"].x - link["to"].x) > 0.02 or abs(
                        candidate["to"].y - link["to"].y) > 0.02:
                    continue
            found = candidate
            break
        if found is None:
            raise DualGeometryError(f"bilingual link destination was not preserved: {link.get('kind')}")
        remaining.remove(found)


def _dual_destinations(links: list[dict], *, translated: bool, widths: list[float],
                       source_width: float, document) -> list[dict]:
    destinations = []
    for link in links:
        destination = link_destination(
            link, source_width if translated else 0.0, widths if translated else None,
            file_target=raw_file_target(document, link))
        if destination is None:
            continue
        if destination["kind"] == fitz.LINK_GOTO:
            destination["page"] = int(destination["page"])
        destinations.append(destination)
    return destinations


def _insert_link(page: fitz.Page, destination: dict) -> None:
    # This PyMuPDF version interpolates URI text into a PDF literal string.
    if destination["kind"] == fitz.LINK_URI:
        uri = destination["uri"]
        escaped = uri.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        destination = dict(destination, uri=escaped)
    page.insert_link(destination)


def build_dual_pdf(source: Path, translated: Path, output: Path) -> dict:
    """Place each source page beside its translated page without rasterization."""
    source, translated, output = Path(source), Path(translated), Path(output)
    if output.resolve() in {source.resolve(), translated.resolve()}:
        raise DualGeometryError("bilingual output cannot overwrite an input")
    warnings = []
    expected = []
    left = fitz.open(source)
    right = fitz.open(translated)
    dual = fitz.open()
    try:
        if len(left) != len(right):
            raise DualGeometryError("source/translation page count mismatch")
        widths = [page.rect.width for page in left]
        page_count = len(left)
        for index, (original, translation) in enumerate(zip(left, right)):
            if _geometry(original) != _geometry(translation):
                raise DualGeometryError(f"page geometry mismatch at page {index + 1}")
            page = dual.new_page(width=original.rect.width * 2, height=original.rect.height)
            page.show_pdf_page(fitz.Rect(0, 0, original.rect.width, original.rect.height), left, index)
            page.show_pdf_page(fitz.Rect(original.rect.width, 0, original.rect.width * 2,
                                         original.rect.height), right, index)
        # Link targets may refer to later pages, so every dual page must exist
        # before any internal annotation is inserted.
        for index, (original, translation) in enumerate(zip(left, right)):
            page = dual[index]
            # show_pdf_page does not import link annotations. Copy them after the
            # page forms are established; internal targets need dual-page x offsets.
            expected.append((_dual_destinations(original.get_links(), translated=False,
                                                widths=widths, source_width=widths[index],
                                                document=original),
                             _dual_destinations(translation.get_links(), translated=True,
                                                widths=widths, source_width=widths[index],
                                                document=translation),
                             widths, index))
            for link in original.get_links():
                destination = link_destination(
                    link, file_target=raw_file_target(original, link))
                if destination is None:
                    warnings.append({"page": index + 1, "warning": "unresolved_internal_link"})
                    continue
                if destination["kind"] == fitz.LINK_GOTO:
                    destination["page"] = int(destination["page"])
                _insert_link(page, destination)
            for link in translation.get_links():
                destination = link_destination(
                    link, widths[index], widths, file_target=raw_file_target(translation, link))
                if destination is None:
                    warnings.append({"page": index + 1, "warning": "unresolved_internal_link"})
                    continue
                if destination["kind"] == fitz.LINK_GOTO:
                    destination["page"] = int(destination["page"])
                _insert_link(page, destination)
        output.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".pdf",
                                                 dir=output.parent)
        os.close(descriptor)
        try:
            dual.save(temporary, garbage=4, deflate=True)
            dual.close()
            with fitz.open(temporary) as verified:
                if len(verified) != len(left):
                    raise DualGeometryError("bilingual readback page count mismatch")
                for index, page in enumerate(verified):
                    if abs(page.rect.width - left[index].rect.width * 2) > 0.02 or abs(
                            page.rect.height - left[index].rect.height) > 0.02:
                        raise DualGeometryError("bilingual readback geometry mismatch")
                    # Margin annotations can straddle the fold. Match both sides
                    # together using exact, already shifted rectangles and targets.
                    destinations = [
                        link_destination(link, file_target=raw_file_target(verified, link))
                        for link in page.get_links()
                    ]
                    if any(link is None for link in destinations):
                        raise DualGeometryError("bilingual readback contains an unresolved link")
                    combined = expected[index][0] + expected[index][1]
                    _verify_links(combined, destinations)
                    if len(destinations) != len(combined):
                        raise DualGeometryError("unexpected bilingual link count")
            os.replace(temporary, output)
            directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(temporary).unlink(missing_ok=True)
    finally:
        if not left.is_closed:
            left.close()
        if not right.is_closed:
            right.close()
        if not dual.is_closed:
            dual.close()
    return {"pages": page_count, "page_width_scale": 2, "links_verified": True,
            "warnings": warnings, "alternating_pages": False}
