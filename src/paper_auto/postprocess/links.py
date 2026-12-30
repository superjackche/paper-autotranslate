"""Restore native PDF links without BabelDOC 0.6 intermediate-layout dependencies."""
from __future__ import annotations

from urllib.parse import urlsplit

import pymupdf as fitz


def raw_file_target(document, link: dict) -> str | None:
    """Read the exact file specification without PyMuPDF's URL normalization."""
    xref = link.get("xref")
    if not isinstance(xref, int) or xref <= 0:
        return None
    if hasattr(document, "parent"):
        document = document.parent
    if not hasattr(document, "xref_get_key"):
        return None
    for key in ("A/F/UF", "A/F/F"):
        kind, value = document.xref_get_key(xref, key)
        if kind == "string":
            return value
    kind, value = document.xref_get_key(xref, "A/F")
    return value if kind == "string" else None


def link_destination(link: dict, x_shift: float = 0.0, page_widths: list[float] | None = None,
                     *, file_target: str | None = None):
    kind = link.get("kind")
    if kind == fitz.LINK_NAMED:
        if not isinstance(link.get("to"), fitz.Point) or link.get("page", -1) < 0:
            return None
        kind = fitz.LINK_GOTO
    destination = {"kind": kind,
                   "from": fitz.Rect(link["from"]) + (x_shift, 0, x_shift, 0)}
    if kind == fitz.LINK_GOTO:
        if not isinstance(link.get("to"), fitz.Point) or link.get("page", -1) < 0:
            return None
        target_shift = page_widths[int(link["page"])] if page_widths is not None else 0.0
        point = fitz.Point(link["to"])
        destination.update({"page": int(link["page"]),
                            "to": fitz.Point(point.x + target_shift, point.y)})
    elif kind == fitz.LINK_URI:
        destination["uri"] = link.get("uri")
    elif kind in {fitz.LINK_LAUNCH, fitz.LINK_GOTOR}:
        target = file_target if file_target is not None else link.get("file")
        if not isinstance(target, str):
            return None
        destination["kind"] = fitz.LINK_LAUNCH
        raw_target = target
        target = target.strip()
        parsed = urlsplit(target)
        if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
            destination["kind"] = fitz.LINK_URI
            destination["uri"] = target
        else:
            destination["file"] = raw_target
    else:
        return None
    return destination


def translated_link_rect(source_page, output_page, source_rect: fitz.Rect,
                         panel_origin: float = 0.0) -> fitz.Rect | None:
    label = source_page.get_textbox(source_rect).strip()
    panel = fitz.Rect(panel_origin, 0, panel_origin + source_page.rect.width,
                      source_page.rect.height)
    origin = (source_rect.tl + source_rect.br) / 2
    candidates = [rect for rect in output_page.search_for(label)
                  if rect.intersects(panel)] if label else []
    if not candidates:
        return None
    return min(candidates, key=lambda rect: abs(((rect.tl + rect.br) / 2) - origin))


def restore_links(source, output, *, translated: bool = False, dual: bool = False) -> list[dict]:
    """Copy source links to the source panel and optionally recover translated hotspots.

    output must be a one-page-per-source PDF (mono or side-by-side). Returned
    warnings never permit an invisible or misplaced hotspot. Multiple translated
    anchors are allowed and each one retains the same destination.
    """
    warnings = []
    if len(source) != len(output):
        raise ValueError("link restoration page count mismatch")
    widths = [page.rect.width for page in source]
    for index, original in enumerate(source):
        page = output[index]
        existing = {(round(link["from"].x0, 4), round(link["from"].y0, 4),
                     round(link["from"].x1, 4), round(link["from"].y1, 4), link.get("uri"),
                     link.get("page"), str(link.get("to")))
                    for link in page.get_links()}
        for link in original.get_links():
            source_destination = link_destination(
                link, file_target=raw_file_target(original, link))
            if source_destination is None:
                warnings.append({"page": index + 1, "warning": "unresolved_internal_link"})
                continue
            if dual and source_destination["kind"] == fitz.LINK_GOTO:
                source_destination["page"] = int(source_destination["page"])
            page.insert_link(source_destination)
            if not translated:
                continue
            target = translated_link_rect(original, page, fitz.Rect(link["from"]),
                                          original.rect.width if dual else 0.0)
            if target is None:
                warnings.append({"page": index + 1, "warning": "translated_link_anchor_missing"})
                continue
            for anchor in target if isinstance(target, list) else [target]:
                destination = link_destination(
                    link, page_widths=widths if dual else None,
                    file_target=raw_file_target(original, link))
                if dual and destination["kind"] == fitz.LINK_GOTO:
                    destination["page"] = int(destination["page"])
                destination["from"] = anchor
                key = (round(anchor.x0, 4), round(anchor.y0, 4), round(anchor.x1, 4),
                       round(anchor.y1, 4), destination.get("uri"), destination.get("page"),
                       str(destination.get("to")))
                if key not in existing:
                    page.insert_link(destination)
                    existing.add(key)
    return warnings
