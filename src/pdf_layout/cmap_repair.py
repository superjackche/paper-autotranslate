"""Narrow BabelDOC 0.6.4 CMap repair ported from upstream PR #604.

The native subsetter retains outline-less glyphs such as spaces, but the old
CMap rebuild dropped them. Re-emit the parsed map instead of deriving it from
outlines, preserving source Unicode and compacting ranges.
"""

from __future__ import annotations

import itertools
import logging
import re
import unicodedata

_EXTRA_FONT_NAMES = set()
logger = logging.getLogger(__name__)


def register_cmap_font_name(name):
    _EXTRA_FONT_NAMES.add((name or "").split("+", 1)[-1])


def _batched(iterable, n):
    iterator = iter(iterable)
    while batch := tuple(itertools.islice(iterator, n)):
        yield batch


def _mapping_tokens(text):
    return re.findall(rb"<([a-fA-F0-9]+)>", text)


def _unicode_sequence(token):
    raw = bytes.fromhex(token.decode("ascii"))
    if not raw or len(raw) % 2:
        raise ValueError("Invalid UTF-16 CMap destination")
    try:
        return tuple(ord(char) for char in raw.decode("utf-16-be"))
    except UnicodeDecodeError as error:
        raise ValueError("Invalid Unicode scalar in CMap") from error


def _normalize_destination(codes):
    if len(codes) != 1:
        return tuple(codes)
    code = codes[0]
    if code == 0x00A0:
        return 0x0020
    if 0x2F00 <= code <= 0x2FD5 or 0xF900 <= code <= 0xFAFF:
        value = unicodedata.normalize("NFKC", chr(code))
        if len(value) == 1:
            return ord(value)
    return code


def parse_cmap(data):
    cmap = {}
    if len(data) > 16 * 1024 * 1024:
        raise ValueError("CMap exceeds size limit")
    for match in re.finditer(
        rb"\s+beginbfrange\s*(?P<r>.*?)endbfrange", data, re.DOTALL
    ):
        body = match.group("r")
        for entry in re.finditer(
            rb"<([a-fA-F0-9]+)>\s*<([a-fA-F0-9]+)>\s*(\[[^\]]*\]|<[a-fA-F0-9]+>)",
            body,
        ):
            start = int(entry.group(1), 16)
            stop = int(entry.group(2), 16)
            if stop < start or stop - start >= 0x10000:
                raise ValueError("CMap bfrange exceeds expansion limit")
            destination = entry.group(3)
            if destination.startswith(b"["):
                codes = [
                    _normalize_destination(_unicode_sequence(token))
                    for token in _mapping_tokens(destination)
                ]
                if len(codes) != stop - start + 1:
                    raise ValueError("CMap bfrange destination count mismatch")
                for glyph, code in zip(range(start, stop + 1), codes):
                    cmap[glyph] = code
                    if len(cmap) > 0x10000:
                        raise ValueError("CMap exceeds mapping limit")
            else:
                base = _unicode_sequence(_mapping_tokens(destination)[0])
                for glyph in range(start, stop + 1):
                    codes = base[:-1] + (base[-1] + glyph - start,)
                    if any(code > 0x10FFFF or 0xD800 <= code <= 0xDFFF for code in codes):
                        raise ValueError("Invalid Unicode scalar in CMap")
                    cmap[glyph] = _normalize_destination(codes)
                    if len(cmap) > 0x10000:
                        raise ValueError("CMap exceeds mapping limit")
    for match in re.finditer(
        rb"\s+beginbfchar\s*(?P<c>(<[0-9a-fA-F]+>\s*)+)endbfchar", data
    ):
        tokens = _mapping_tokens(match.group("c"))
        index = 0
        while index + 1 < len(tokens):
            glyph = int(tokens[index], 16)
            code = _normalize_destination(_unicode_sequence(tokens[index + 1]))
            index += 2
            cmap[glyph] = code
            if len(cmap) > 0x10000:
                raise ValueError("CMap exceeds mapping limit")
    return cmap


_HEAD = """\
/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /Adobe-Identity-UCS def
/CMapType 2 def
1 begincodespacerange
<0000> <FFFF>
endcodespacerange"""
_TAIL = """\
endcmap
CMapName currentdict /CMap defineresource pop
end
end"""


def _format_scalar(code):
    if type(code) is not int or code < 0 or code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
        raise ValueError("Invalid Unicode scalar in CMap")
    if code < 0x10000:
        return f"{code:04x}"
    code -= 0x10000
    high = 0xD800 + (code >> 10)
    low = 0xDC00 + (code & 0b1111111111)
    return f"{high:04x}{low:04x}"


def _format_destination(value):
    if type(value) is int:
        codes = (value,)
    elif isinstance(value, (tuple, list)) and value:
        codes = value
    else:
        raise ValueError("Invalid Unicode scalar in CMap")
    formatted = []
    index = 0
    while index < len(codes):
        code = codes[index]
        if type(code) is not int:
            raise ValueError("Invalid Unicode scalar in CMap")
        if 0xD800 <= code <= 0xDBFF:
            if index + 1 >= len(codes) or not 0xDC00 <= codes[index + 1] <= 0xDFFF:
                raise ValueError("Invalid Unicode scalar in CMap")
            scalar = 0x10000 + ((code - 0xD800) << 10) + codes[index + 1] - 0xDC00
            formatted.append(_format_scalar(scalar))
            index += 2
            continue
        if 0xDC00 <= code <= 0xDFFF:
            raise ValueError("Invalid Unicode scalar in CMap")
        formatted.append(_format_scalar(code))
        index += 1
    return "".join(formatted)


def format_cmap(cmap, used):
    pairs = []
    for glyph in used:
        code = cmap.get(glyph)
        if code is None:
            continue
        _format_destination(code)
        pairs.append((glyph, code))
    pairs.sort()
    ranges = []
    characters = []
    index = 0
    while index < len(pairs):
        glyph, code = pairs[index]
        end = index
        while (
            end + 1 < len(pairs)
            and pairs[end + 1][0] == pairs[end][0] + 1
            and type(pairs[end + 1][1]) is int
            and type(pairs[end][1]) is int
            and pairs[end + 1][1] == pairs[end][1] + 1
            and pairs[end][1] < 0x10000
        ):
            end += 1
        if end >= index + 1:
            ranges.append((glyph, pairs[end][0], code))
            index = end + 1
        else:
            characters.append((glyph, code))
            index += 1
    lines = [_HEAD]
    for block in _batched(ranges, 100):
        lines.append(f"{len(block)} beginbfrange")
        for start, stop, base in block:
            lines.append(f"<{start:04x}> <{stop:04x}> <{base:04x}>")
        lines.append("endbfrange")
    for block in _batched(characters, 100):
        lines.append(f"{len(block)} beginbfchar")
        for glyph, code in block:
            lines.append(f"<{glyph:04x}><{_format_destination(code)}>")
        lines.append("endbfchar")
    lines.append(_TAIL)
    return "\n".join(lines)


def repair_font(doc, xref):
    kind, value = doc.xref_get_key(xref, "ToUnicode")
    if kind != "xref":
        return False
    map_xref = int(re.search(r"\d+", value).group())
    cmap = parse_cmap(doc.xref_stream(map_xref))
    if not cmap:
        return False
    doc.update_stream(map_xref, format_cmap(cmap, cmap.keys()).encode())
    return True


def install_cmap_repair(expected_names):
    """Replace the native outline-based CMap rewrite with upstream PR #604."""
    from babeldoc.format.pdf import high_level
    from babeldoc.format.pdf.document_il.backend import pdf_creater

    if getattr(pdf_creater, "_zotero_cmap_repair", False):
        return
    names = set(expected_names) | _EXTRA_FONT_NAMES

    def reproduce(doc):
        names.update(_EXTRA_FONT_NAMES)
        seen = set()
        for page in doc:
            try:
                fonts = page.get_fonts(full=True)
            except Exception as exc:
                logger.warning("Cannot inspect PDF font resources: %s", exc)
                continue
            for xref, extension, _kind, base, resource, *_ in fonts:
                if xref in seen or extension != "ttf":
                    continue
                if base.split("+", 1)[-1] not in names or ".ttf" not in resource:
                    continue
                try:
                    repair_font(doc, xref)
                except (ValueError, OverflowError, RuntimeError) as exc:
                    logger.warning("Skipping invalid CMap on font %s: %s", base, exc)
                    continue
                seen.add(xref)
        return doc

    pdf_creater.reproduce_cmap = reproduce
    high_level.reproduce_cmap = reproduce
    pdf_creater._zotero_cmap_repair = True
