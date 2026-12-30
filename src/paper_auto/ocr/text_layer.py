"""OCR text-layer construction and source-pixel-preserving prepared PDFs."""

import json
import os
import re
import shutil
from hashlib import sha256
from pathlib import Path

import fitz
from fontTools.agl import toUnicode
from fontTools.ttLib import TTLibError
from paper_auto.embedded_face import embedded_face

from pdf_layout.cmap_repair import format_cmap, parse_cmap

from .classifier import classify_pages
from .gateway import OCRError, OCRGateway, add_text_layer, atomic_json

_TYPE1_MATH_ALIASES = {
    "parenleftbig": "parenleft",
    "parenrightbig": "parenright",
    "parenleftBig": "parenleft",
    "parenrightBig": "parenright",
    "parenleftbigg": "parenleft",
    "parenrightbigg": "parenright",
    "radicalbig": "radical",
    "radicalBigg": "radical",
    "tildewide": "asciitilde",
    "braceleftbig": "braceleft",
    "bracerightbig": "braceright",
    "braceleftBig": "braceleft",
    "bracerightBig": "braceright",
    "braceleftbigg": "braceleft",
    "bracerightbigg": "braceright",
    "braceleftBigg": "braceleft",
    "bracerightBigg": "braceright",
    "bracketleftbig": "bracketleft",
    "bracketrightbig": "bracketright",
    "bracketleftbigg": "bracketleft",
    "bracketrightbigg": "bracketright",
    "summationdisplay": "summation",
    "summationdisplay.1": "summation",
    "summationtext": "summation",
    "uniontext": "union",
    "radicalbt": "radical",
    "radicaltp": "radical",
    "radicalvertex": "radical",
    "vextenddouble": "bardbl",
    "vextendsingle": "bar",
    "parenleftBigg": "parenleft",
    "parenrightBigg": "parenright",
    "bracketleftBig": "bracketleft",
    "bracketrightBig": "bracketright",
    "bracketleftBigg": "bracketleft",
    "bracketrightBigg": "bracketright",
    "angbracketleftbig": "angleleft",
    "angbracketrightbig": "angleright",
    "angbracketleftBig": "angleleft",
    "angbracketrightBig": "angleright",
    "angbracketleftbigg": "angleleft",
    "angbracketrightbigg": "angleright",
    "angbracketleftBigg": "angleleft",
    "angbracketrightBigg": "angleright",
    "floorleftbig": "bracketleft",
    "floorrightbig": "bracketright",
    "ceilingleftbig": "bracketleft",
    "ceilingrightbig": "bracketright",
    "productdisplay": "product",
    "producttext": "product",
    "integraldisplay": "integral",
    "integraltext": "integral",
    "uniondisplay": "union",
    "intersectiondisplay": "intersection",
    "intersectiontext": "intersection",
}


def sha256_file(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_pixels(page: fitz.Page) -> bytes:
    return page.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False).samples


def _validate_pages(document: fitz.Document, pages: list[int]) -> None:
    if not pages or any(page < 1 or page > len(document) for page in pages):
        raise ValueError("OCR pages are outside the source document")


def _validated_ocr_text(text: str) -> str:
    if not text or "\ufffd" in text or "\x00" in text:
        raise ValueError("OCR text contains an invalid Unicode mapping")
    return text


def add_math_text(page: fitz.Page, rect: fitz.Rect, text: str) -> int:
    """Insert the recognized LaTeX expression as invisible, searchable text.

    Formula blocks are protected vector objects. The OCR layer records the
    recognizer's literal math markup; it neither redraws the formula nor drops
    its markup. Native page content stays underneath untouched.
    """
    text = _validated_ocr_text(text.strip())
    tokens = re.findall(r"\$[^$]+\$|[^\s$]+", text)
    if not tokens:
        return 0
    codepoints = {ord(char) for token in tokens for char in token if not char.isspace()}
    candidates: list[fitz.Font] = [fitz.Font("helv"), fitz.Font("cjk")]
    symbols = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if symbols.is_file():
        candidates.append(fitz.Font(fontfile=str(symbols)))
    for extra_name in ("zadb", "symb"):
        try:
            candidates.append(fitz.Font(extra_name))
        except Exception:
            pass
    single_font = next(
        (cand for cand in candidates if all(cand.has_glyph(cp) for cp in codepoints)),
        None,
    )
    if single_font is None:
        # Verify every individual non-space codepoint is representable by at least one font.
        if not all(any(cand.has_glyph(cp) for cand in candidates) for cp in codepoints):
            raise ValueError("Math OCR text is not representable in its Unicode CMap")

    def _font_for_char(ch: str) -> fitz.Font:
        if single_font is not None:
            return single_font
        cp = ord(ch)
        for cand in candidates:
            if cand.has_glyph(cp):
                return cand
        raise ValueError("Math OCR text is not representable in its Unicode CMap")

    def _token_runs(token: str) -> list[tuple[fitz.Font, str]]:
        if single_font is not None:
            return [(single_font, token)]
        runs: list[tuple[fitz.Font, str]] = []
        for ch in token:
            if ch.isspace():
                f, out_ch = space_font, " "
            else:
                f, out_ch = _font_for_char(ch), ch
            if runs and runs[-1][0] is f:
                runs[-1] = (f, runs[-1][1] + out_ch)
            else:
                runs.append((f, out_ch))
        return runs

    space_font = single_font or candidates[0]
    token_runs = [_token_runs(token) for token in tokens]
    size = min(12, rect.height * 0.8)
    while size >= 0.5:
        rows: list[list[tuple[list[tuple[fitz.Font, str]], float]]] = []
        row: list[tuple[list[tuple[fitz.Font, str]], float]] = []
        width = 0.0
        for runs in token_runs:
            length = sum(f.text_length(piece, fontsize=size) for f, piece in runs)
            if length > rect.width:
                break
            if row and width + length > rect.width:
                rows.append(row)
                row, width = [], 0.0
            row.append((runs, width))
            width += length + space_font.text_length(" ", fontsize=size)
        else:
            if rows or row:
                rows.append(row)
            if rows and sum(size * 1.2 for _ in rows) <= rect.height:
                break
        size *= 0.9
    else:
        raise ValueError("Math OCR block cannot fit without losing text")
    writer = fitz.TextWriter(page.rect)
    baseline = rect.y0
    for row in rows:
        baseline += size
        for runs, offset in row:
            cursor = rect.x0 + offset
            for f, piece in runs:
                writer.append((cursor, baseline), piece, font=f, fontsize=size)
                cursor += f.text_length(piece, fontsize=size)
        baseline += size * 0.2
    writer.write_text(page, render_mode=3)
    return len(text)


def _encoding_name(document: fitz.Document, xref: int) -> str | None:
    kind, value = document.xref_get_key(xref, "Encoding")
    if kind == "xref":
        return _encoding_name(document, int(value.split()[0]))
    if not isinstance(value, str) or value == "null":
        return None
    match = re.search(r"/BaseEncoding\s+(/[^\s/>]+)", value)
    if match:
        return match.group(1)
    return value if value.startswith("/") else None


def _type1_glyph_names(document: fitz.Document, xref: int) -> dict[int, str]:
    """Resolve effective Type1 encoding, including inherited /Differences."""
    kind, encoding = document.xref_get_key(xref, "Encoding")
    if kind == "xref":
        kind, encoding = document.xref_get_key(int(encoding.split()[0]), "")
    differences = None
    if kind == "dict":
        match = re.search(r"/Differences\s*(\[[^\]]*\])", encoding)
        if match:
            differences = match.group(1)
    elif kind == "array":
        differences = encoding
    elif kind == "string" and encoding.startswith("["):
        differences = encoding
    if differences is None:
        kind, inherited = document.xref_get_key(xref, "Differences")
        if kind == "array":
            differences = inherited
    if not isinstance(differences, str):
        return {}
    if not differences.startswith("["):
        differences = "[" + differences + "]"
    names: dict[int, str] = {}
    code = 0
    for token in re.findall(r"/[^\s/>\[\]<>()]+|\d+", differences):
        if token.isdigit():
            code = int(token)
        else:
            names[code] = token[1:]
            code += 1
    return names


def _type1_charstring_names(document: fitz.Document, xref: int) -> dict[int, str]:
    """Read descriptor names for legacy fonts without a font program."""
    kind, descriptor = document.xref_get_key(xref, "FontDescriptor")
    if kind != "xref":
        return {}
    kind, charset = document.xref_get_key(int(descriptor.split()[0]), "CharSet")
    if kind != "string":
        return {}
    charset = charset.removeprefix("(").removesuffix(")")
    names = re.findall(r"/([^\s/<>()\[\]]+)", charset)
    return {index: name for index, name in enumerate(names, start=1)}


def _type1_program_encoding(document: fitz.Document, xref: int) -> dict[int, str]:
    kind, descriptor = document.xref_get_key(xref, "FontDescriptor")
    if kind != "xref":
        return {}
    kind, font_file = document.xref_get_key(int(descriptor.split()[0]), "FontFile")
    if kind != "xref":
        return {}
    data = document.xref_stream(int(font_file.split()[0]))
    header = data.split(b"currentfile eexec", 1)[0].decode("latin1")
    start = header.find("/Encoding")
    if start < 0:
        return {}
    end = header.find("readonly def", start)
    if end < 0:
        return {}
    encoding = header[start:end]
    names = {}
    for match in re.finditer(
        r"dup\s+(\d+)\s+/([^\s/]+)\s+put|(\d+)\s+1\s+(\d+)\s*\{[^{}]*?/([^\s/]+)\s+put",
        encoding,
    ):
        if match.group(1):
            code = int(match.group(1))
            names[code] = match.group(2)
        else:
            start_code, stop_code, name = (int(match.group(3)), int(match.group(4)),
                                           match.group(5))
            names.update({value: name for value in range(start_code, stop_code + 1)})
    return names


def _embedded_glyph_name(
    font: fitz.Font | None, glyph: int, descriptor: dict[int, str],
) -> str | None:
    """A PDF CharSet can be alphabetized independently of the glyph order."""
    if font is None:
        return descriptor.get(glyph)
    if not 0 < glyph < font.glyph_count:
        raise ValueError("Invalid embedded Type1 glyph ID")
    name = fitz.mupdf.fz_get_glyph_name2(font.this, glyph)
    if not name or name == ".notdef":
        raise ValueError("Missing embedded Type1 glyph name")
    return name


def _type1_font_metadata(document: fitz.Document, xref: int, font_metadata: dict) -> tuple:
    """Cache the encoding evidence that decides which codes a font can draw."""
    if xref not in font_metadata:
        data = document.extract_font(xref)[3] if hasattr(document, "extract_font") else b""
        font_metadata[xref] = (
            fitz.Font(fontbuffer=data) if data else None,
            _type1_glyph_names(document, xref),
            _type1_program_encoding(document, xref),
            _type1_charstring_names(document, xref),
        )
    return font_metadata[xref]


def _type1_span_repairs_with_groups(
    document: fitz.Document, xref: int, chars: list, font_metadata: dict,
) -> tuple[dict[int, tuple[str, int]], list[list[int]]]:
    """Return code repairs plus per-unmapped-glyph candidate code lists."""
    font, differences, program_encoding, charstring_names = _type1_font_metadata(
        document, xref, font_metadata)
    effective_encoding = {**program_encoding, **differences}
    glyphs: dict[int, tuple[str, int]] = {}
    groups: list[list[int]] = []
    for unicode_code, glyph, _, _ in chars:
        if unicode_code not in {0, 0xFFFD}:
            continue
        name = _embedded_glyph_name(font, glyph, charstring_names)
        if name is None:
            name = differences.get(glyph) or program_encoding.get(glyph)
        if name is None:
            names = list(dict.fromkeys(differences.values()))
            if len(names) != 1:
                raise ValueError(f"Type1 glyph code {glyph} has no unique glyph name")
            name = names[0]
        unicode_text = toUnicode(name) or toUnicode(
            _TYPE1_MATH_ALIASES.get(name)
            or _TYPE1_MATH_ALIASES.get(name.lower(), ""))
        if len(unicode_text) != 1 or unicode_text == "\x00":
            continue
        codes = [code for code, candidate in effective_encoding.items() if candidate == name]
        if not codes and font is not None:
            raise ValueError("Embedded Type1 glyph has no matching character code")
        if not codes:
            codes = [glyph]
        if glyph == 0 and 0 not in codes and not charstring_names and 0 not in differences:
            codes.append(0)
        groups.append(list(codes))
        for code in codes:
            glyphs[code] = (name, ord(unicode_text))
    return glyphs, groups


def _type1_span_repairs(
    document: fitz.Document, xref: int, chars: list, font_metadata: dict,
) -> dict[int, tuple[str, int]]:
    """Codes this span would repair on ``xref``; raises when the font cannot draw it."""
    glyphs, _ = _type1_span_repairs_with_groups(document, xref, chars, font_metadata)
    return glyphs


def _type1_code_range(document: fitz.Document, xref: int) -> tuple[int, int] | None:
    first_kind, first_val = document.xref_get_key(xref, "FirstChar")
    last_kind, last_val = document.xref_get_key(xref, "LastChar")
    if first_kind == "int" and last_kind == "int":
        return int(first_val), int(last_val)
    return None


def _disambiguate_type1_font(
    document: fitz.Document, span: dict, candidates: list[int], font_metadata: dict,
) -> int:
    """Pick the one candidate font whose encoding can draw this span's glyphs.

    A PDF writer may split one logical font into several font objects that share a
    BaseFont name and carry disjoint code ranges. Only the object that actually drew
    the span can map the observed glyph IDs back to character codes, so the others
    are rejected instead of guessed.
    """
    viable = []
    for ref in candidates:
        try:
            glyphs, groups = _type1_span_repairs_with_groups(
                document, ref, span["chars"], font_metadata)
            viable.append((ref, glyphs, groups))
        except (ValueError, RuntimeError):
            continue
    if not viable:
        raise ValueError(f"Type1 font name {span['font']} is ambiguous")
    repaired = [(ref, glyphs, groups) for ref, glyphs, groups in viable if glyphs]
    if len(repaired) > 1:
        in_range = []
        for ref, glyphs, groups in repaired:
            bounds = _type1_code_range(document, ref)
            if bounds is not None and groups and all(
                any(bounds[0] <= code <= bounds[1] for code in codes) for codes in groups
            ):
                in_range.append((ref, glyphs, groups))
        if len(in_range) == 1:
            return in_range[0][0]
        if len(in_range) > 1:
            repaired = in_range
        in_diff = []
        for ref, glyphs, groups in repaired:
            _, differences, _, _ = _type1_font_metadata(document, ref, font_metadata)
            bounds = _type1_code_range(document, ref)
            if groups and all(
                any(
                    code in differences and (bounds is None or bounds[0] <= code <= bounds[1])
                    for code in codes
                )
                for codes in groups
            ):
                in_diff.append((ref, glyphs, groups))
        if len(in_diff) == 1:
            return in_diff[0][0]
        raise ValueError(f"Type1 font name {span['font']} is ambiguous")
    return repaired[0][0] if repaired else viable[0][0]


def repair_type1_cmaps(document: fitz.Document) -> list[dict]:
    """Repair unmapped Type1 codes in memory without changing source bytes."""
    repairs = []
    repair_pages: dict[int, set[int]] = {}
    mappings = {}
    font_metadata = {}
    for page in document:
        fonts = {font[0] for font in page.get_fonts(full=True)}
        # A shared font may occur on pages that contain no unmapped glyphs. Its
        # repaired CMap changes text extraction on every page using the font.
        for xref in fonts:
            repair_pages.setdefault(xref, set()).add(page.number + 1)
        exact_names = {_resolved_font_name(document, xref): xref
                       for xref in fonts}
        suffix_names: dict[str, list[int]] = {}
        for xref in fonts:
            name = _resolved_font_name(document, xref)
            suffix = name.split("+", 1)[-1]
            suffix_names.setdefault(suffix, []).append(xref)
            if len(suffix) > 24:
                suffix_names.setdefault(suffix[:24], []).append(xref)
        for span in page.get_texttrace():
            if not any(char[0] in {0, 0xFFFD} for char in span["chars"]):
                continue
            xref = exact_names.get(span["font"])
            if xref is None:
                candidates = suffix_names.get(span["font"], [])
                if len(candidates) > 1 and all(
                    document.xref_get_key(ref, "Subtype") != ("name", "/Type1")
                    for ref in candidates
                ):
                    continue
                if len(candidates) > 1:
                    xref = _disambiguate_type1_font(document, span, candidates, font_metadata)
                else:
                    xref = candidates[0] if candidates else None
            if xref is None or document.xref_get_key(xref, "Subtype") != ("name", "/Type1"):
                continue
            kind, tounicode = document.xref_get_key(xref, "ToUnicode")
            if xref not in mappings:
                mappings[xref] = parse_cmap(
                    document.xref_stream(int(tounicode.split()[0]))
                ) if kind == "xref" else {}
            mapping = mappings[xref]
            span_repairs = _type1_span_repairs(document, xref, span["chars"], font_metadata)
            for code, (_, value) in span_repairs.items():
                mapping[code] = value
            if span_repairs:
                repairs.append({
                    "font_xref": xref,
                    "base_font": document.xref_get_key(xref, "BaseFont")[1],
                    "repaired_codes": {str(code): name
                                       for code, (name, _) in span_repairs.items()},
                    "mapping": {str(code): value for code, (_, value) in span_repairs.items()},
                    "pages": [],
                })
    for repair in repairs:
        xref = repair["font_xref"]
        mapping = mappings[xref]
        kind, tounicode = document.xref_get_key(xref, "ToUnicode")
        cmap_xref = int(tounicode.split()[0]) if kind == "xref" else document.get_new_xref()
        if kind != "xref":
            document.update_object(cmap_xref, "<<>>")
        document.update_stream(cmap_xref, format_cmap(mapping, mapping.keys()).encode("ascii"))
        document.xref_set_key(xref, "ToUnicode", f"{cmap_xref} 0 R")
        repair["pages"] = sorted(repair_pages[xref])
    return repairs


def _parse_cmap_preserving_invalid(data: bytes) -> dict[int, int | tuple[int, ...]]:
    """Parse complete bfchar/bfrange blocks while retaining invalid evidence."""
    if len(data) > 16 * 1024 * 1024:
        raise ValueError("CMap exceeds size limit")
    mapping = {}

    def unicode_values(token: bytes) -> tuple[int, ...]:
        raw = bytes.fromhex(token.decode("ascii"))
        if not raw or len(raw) % 2:
            raise ValueError("invalid UTF-16 CMap destination")
        return tuple(int.from_bytes(raw[index:index + 2], "big")
                     for index in range(0, len(raw), 2))

    def add(code: int, value: int | tuple[int, ...]) -> None:
        mapping[code] = value
        if len(mapping) > 0x10000:
            raise ValueError("CMap exceeds mapping limit")

    blocks = list(re.finditer(
        rb"(\d+)\s+begin(bfrange|bfchar)\s*(.*?)end\2\b", data, re.DOTALL))
    if data.count(b"beginbf") != len(blocks) or data.count(b"endbf") != len(blocks):
        raise ValueError("CMap contains unmatched mapping blocks")
    for match in blocks:
        declared = int(match.group(1))
        kind, body = match.group(2), match.group(3)
        content = body.strip()
        if kind == b"bfchar":
            tokens = re.findall(rb"<([a-fA-F0-9]+)>", content)
            if re.sub(rb"<[a-fA-F0-9]+>", b"", content).strip() or len(tokens) != declared * 2:
                raise ValueError("CMap bfchar block is malformed")
            for index in range(0, len(tokens), 2):
                value = unicode_values(tokens[index + 1])
                add(int(tokens[index], 16), value[0] if len(value) == 1 else value)
            continue
        entries = []
        position = 0
        pattern = re.compile(
            rb"<([a-fA-F0-9]+)>\s*<([a-fA-F0-9]+)>\s*(\[[^\]]*\]|<[a-fA-F0-9]+>)")
        while position < len(content):
            while position < len(content) and content[position:position + 1].isspace():
                position += 1
            if position == len(content):
                break
            entry = pattern.match(content, position)
            if entry is None:
                raise ValueError("CMap bfrange block is malformed")
            entries.append(entry)
            position = entry.end()
        if len(entries) != declared:
            raise ValueError("CMap bfrange entry count mismatch")
        for entry in entries:
            first, last = int(entry.group(1), 16), int(entry.group(2), 16)
            if last < first or last - first >= 0x10000:
                raise ValueError("CMap bfrange exceeds expansion limit")
            destination = entry.group(3)
            if destination.startswith(b"["):
                tokens = re.findall(rb"<([a-fA-F0-9]+)>", destination)
                if re.sub(rb"<[a-fA-F0-9]+>", b"", destination).strip():
                    raise ValueError("CMap bfrange destination is malformed")
                values = [unicode_values(token) for token in tokens]
                if len(values) != last - first + 1:
                    raise ValueError("CMap bfrange destination count mismatch")
                for code, value in zip(range(first, last + 1), values):
                    add(code, value[0] if len(value) == 1 else value)
            else:
                tokens = re.findall(rb"<([a-fA-F0-9]+)>", destination)
                if len(tokens) != 1:
                    raise ValueError("CMap bfrange destination is malformed")
                base = unicode_values(tokens[0])
                for code in range(first, last + 1):
                    value = base[:-1] + (base[-1] + code - first,)
                    if any(point > 0x10FFFF for point in value):
                        raise ValueError("CMap destination exceeds Unicode range")
                    add(code, value[0] if len(value) == 1 else value)
    return mapping


def _cmap_codespace_width(data: bytes) -> int | None:
    """Return 2 for standard <0000><FFFF> CID CMaps, 1 for <00><FF> simple CMaps."""
    blocks = list(re.finditer(
        rb"(\d+)\s+begincodespacerange\s*(.*?)endcodespacerange",
        data, re.DOTALL))
    if len(blocks) != 1:
        return None
    count, body = int(blocks[0].group(1)), blocks[0].group(2)
    ranges = re.findall(rb"<([a-fA-F0-9]+)>\s*<([a-fA-F0-9]+)>", body)
    if count != 1 or len(ranges) != 1:
        return None
    low, high = ranges[0][0].upper(), ranges[0][1].upper()
    if (low, high) == (b"0000", b"FFFF"):
        return 2
    if (low, high) == (b"00", b"FF"):
        return 1
    return None


def _has_default_cmap_codespace(data: bytes) -> bool:
    return _cmap_codespace_width(data) == 2


def _format_one_byte_cmap(mapping: dict[int, int | tuple[int, ...]]) -> bytes:
    """Format a 1-byte (<00> <FF>) ToUnicode CMap for simple TrueType/Type3 fonts."""
    lines = [
        "/CIDInit /ProcSet findresource begin",
        "12 dict begin",
        "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /Adobe-Identity-UCS def",
        "/CMapType 2 def",
        "1 begincodespacerange",
        "<00> <FF>",
        "endcodespacerange",
    ]
    items = sorted((code, value) for code, value in mapping.items() if 0 <= code <= 0xFF)
    for start in range(0, len(items), 100):
        chunk = items[start:start + 100]
        rows = []
        for code, value in chunk:
            if isinstance(value, tuple):
                dest = b"".join(point.to_bytes(2, "big") for point in value).hex().upper()
            elif value <= 0xFFFF:
                dest = f"{value:04X}"
            else:
                dest = chr(value).encode("utf-16-be").hex().upper()
            rows.append(f"<{code:02X}> <{dest}>")
        lines.append(f"{len(rows)} beginbfchar")
        lines.extend(rows)
        lines.append("endbfchar")
    lines.extend([
        "endcmap",
        "CMapName currentdict /CMap defineresource pop",
        "end",
        "end",
        "",
    ])
    return "\n".join(lines).encode("ascii")


def _invalid_cmap_unicode(value) -> bool:
    values = value if isinstance(value, (tuple, list)) else (value,)
    if not values:
        return True
    for index, code in enumerate(values):
        if type(code) is not int or code < 0 or code > 0x10FFFF or code in {0, 0xFFFD}:
            return True
        if 0xD800 <= code <= 0xDBFF:
            if index + 1 >= len(values) or not 0xDC00 <= values[index + 1] <= 0xDFFF:
                return True
        elif 0xDC00 <= code <= 0xDFFF:
            if index == 0 or not 0xD800 <= values[index - 1] <= 0xDBFF:
                return True
    return False


# Cambria Math 6.99 omits two mathematical-italic aliases from its cmap.
# The complete subset-font digest and compiled glyf byte digests bind these
# corrections to the exact outlines whose glyphs were verified. A different
# font or glyph version never inherits the mapping.
_CAMBRIA_MATH_699_ALIASES = {
    "84e70ccc1664482f4a960442c7a166c91a1b2cf98ff88c33cb73f79403f66d7b": {
        3021: (0x1D447, "eeca9b73acfbf9bc4937a577b864cf3412b1231e44d802a6803b22e76b110b55"),
        3045: (0x1D45F, "dc5f30f634a17a216ebbf0154c727341c1929f3d0921854ff70a90ea1c2f9ff5"),
    },
}


def _format_cmap_with_invalid(mapping: dict[int, int | tuple[int, ...]]) -> bytes:
    """Serialize valid mappings normally and retain invalid UTF-16 evidence."""
    valid = {code: value for code, value in mapping.items()
             if not _invalid_cmap_unicode(value)}
    text = format_cmap(valid, valid.keys())
    invalid = [(code, value) for code, value in mapping.items()
               if _invalid_cmap_unicode(value)]
    if invalid:
        for start in range(0, len(invalid), 100):
            rows = []
            for code, value in invalid[start:start + 100]:
                values = value if isinstance(value, tuple) else (value,)
                destination = b''.join(point.to_bytes(2, 'big') for point in values).hex()
                rows.append(f'<{code:04X}><{destination}>')
            block = f'{len(rows)} beginbfchar\n' + '\n'.join(rows) + '\nendbfchar\n'
            text = text.replace('endcmap', block + 'endcmap')
    return text.encode('ascii')


def repair_invalid_cid_cmaps(document: fitz.Document) -> list[dict]:
    """Replace invalid CID TrueType ToUnicode entries using embedded cmap evidence.

    Publishers sometimes emit a lone UTF-16 high surrogate for mathematical
    scalar characters. Only a unique CID -> GID -> Unicode scalar proof is
    accepted; missing or ambiguous evidence leaves the original CMap untouched
    so the existing prepared-PDF validation still fails closed.
    """
    repair_pages: dict[int, set[int]] = {}
    for page in document:
        for xref, extension, subtype, *_ in page.get_fonts(full=True):
            if subtype == "Type0" and extension == "ttf":
                repair_pages.setdefault(xref, set()).add(page.number + 1)
    repairs = []
    for xref, pages in sorted(repair_pages.items()):
        kind, tounicode = document.xref_get_key(xref, "ToUnicode")
        if kind != "xref":
            continue
        try:
            cmap_data = document.xref_stream(int(tounicode.split()[0]))
            if not _has_default_cmap_codespace(cmap_data):
                continue
            mapping = _parse_cmap_preserving_invalid(cmap_data)
        except ValueError:
            continue
        invalid = {code: value for code, value in mapping.items()
                   if _invalid_cmap_unicode(value)}
        if not invalid:
            continue
        kind, descendants = document.xref_get_key(xref, "DescendantFonts")
        if kind != "array":
            continue
        match = re.search(r"\d+", descendants)
        if match is None:
            continue
        descendant = int(match.group())
        kind, cid_to_gid = document.xref_get_key(descendant, "CIDToGIDMap")
        gid_stream = None
        if kind == "xref":
            gid_stream = document.xref_stream(int(cid_to_gid.split()[0]))
        elif not (kind == "name" and cid_to_gid == "/Identity"):
            continue

        def glyph_id(code: int) -> int | None:
            if gid_stream is None:
                return code
            if code < 0 or (code + 1) * 2 > len(gid_stream):
                return None
            return int.from_bytes(gid_stream[code * 2:code * 2 + 2], "big")

        _, extension, _, data = document.extract_font(xref)
        if extension != "ttf" or not data:
            continue
        try:
            font = embedded_face(data, document.xref_get_key(xref, "BaseFont")[1])
        except TTLibError:
            continue
        with font:
            if "cmap" not in font or "glyf" not in font:
                continue
            order = font.getGlyphOrder()
            unicode_by_gid: dict[int, set[int]] = {}
            for table in font['cmap'].tables:
                if not table.isUnicode():
                    continue
                for point, name in table.cmap.items():
                    if _invalid_cmap_unicode(point):
                        continue
                    unicode_by_gid.setdefault(font.getGlyphID(name), set()).add(point)
            replacements = {}
            aliases = _CAMBRIA_MATH_699_ALIASES.get(sha256(data).hexdigest(), {})
            for code in invalid:
                gid = glyph_id(code)
                if gid is None or gid >= len(order):
                    continue
                alias = aliases.get(gid)
                if alias is not None:
                    point, glyph_digest = alias
                    if sha256(font['glyf'][order[gid]].compile(font['glyf'])).hexdigest() == glyph_digest:
                        replacements[code] = point
                        continue
                points = unicode_by_gid.get(gid, set())
                if len(points) == 1:
                    replacements[code] = next(iter(points))
        if not replacements:
            continue
        mapping.update(replacements)
        document.update_stream(int(tounicode.split()[0]),
                               _format_cmap_with_invalid(mapping))
        repairs.append({
            "font_xref": xref,
            "base_font": document.xref_get_key(xref, "BaseFont")[1],
            "repaired_codes": {str(code): chr(value) for code, value in replacements.items()},
            "mapping": {str(code): value for code, value in replacements.items()},
            "pages": sorted(pages),
        })
    return repairs


def _invalid_trace_items(span: dict) -> list[tuple]:
    chars = span.get("chars", [])
    invalid = []
    index = 0
    while index < len(chars):
        item = chars[index]
        code = item[0]
        if 0xD800 <= code <= 0xDBFF and index + 1 < len(chars) and 0xDC00 <= chars[index + 1][0] <= 0xDFFF:
            index += 2
            continue
        if code in (0, 0xFFFD) or 0xD800 <= code <= 0xDFFF:
            invalid.append(item)
        index += 1
    return invalid


def _link_identity(link: dict) -> tuple:
    def normalized(value):
        if isinstance(value, (fitz.Rect, fitz.Point)):
            return tuple(round(item, 6) for item in value)
        if isinstance(value, dict):
            return tuple((key, normalized(item)) for key, item in sorted(value.items()))
        if isinstance(value, (list, tuple)):
            return tuple(normalized(item) for item in value)
        return value
    ignored = {"xref", "id"}
    if link.get("namedest"):
        ignored |= {"page", "to", "zoom"}
    return tuple((key, normalized(value)) for key, value in sorted(link.items())
                 if key not in ignored)


def _contains_ordered_text(actual: str, expected: str) -> bool:
    position = 0
    for character in expected:
        position = actual.find(character, position)
        if position < 0:
            return False
        position += 1
    return True


def _resolved_font_name(document: fitz.Document, xref: int) -> str:
    kind, value = document.xref_get_key(xref, "BaseFont")
    if kind == "xref":
        value = document.xref_object(int(value.split()[0])).strip()
        return value[1:] if value.startswith("/") else ""
    return value.lstrip("/") if kind == "name" else ""


def _font_base_name(document: fitz.Document, xref: int) -> str:
    return _resolved_font_name(document, xref).split("+", 1)[-1]


def _type3_charprocs_names(document: fitz.Document, xref: int) -> set[str]:
    kind, charprocs = document.xref_get_key(xref, "CharProcs")
    if kind == "xref":
        kind, charprocs = document.xref_get_key(int(charprocs.split()[0]), "")
    if kind != "dict" or not isinstance(charprocs, str):
        return set()
    return set(re.findall(r"/([^\s/<>()\[\]]+)\s+\d+\s+0\s+R", charprocs))


def _type3_is_bitmap_icon(document: fitz.Document, xref: int) -> bool:
    kind, resources = document.xref_get_key(xref, "Resources")
    if kind == "xref":
        kind, resources = document.xref_get_key(int(resources.split()[0]), "")
    if isinstance(resources, str) and any(
        token in resources for token in ("/ImageB", "/ImageC", "/ImageI")
    ):
        return True
    return False


def repair_type3_cmaps(document: fitz.Document) -> list[dict]:
    """Attach printable Unicode CMaps to unmapped decorative/icon Type3 fonts.

    LaTeX papers frequently embed corresponding-author envelopes or small symbol
    icons as 1-glyph Type3 bitmap fonts (FirstChar=0, LastChar=0, no ToUnicode),
    causing PyMuPDF to extract NUL (0x00) / U+FFFD. Only standard AGL glyph names
    or small icon/bitmap Type3 fonts are repaired; multi-glyph text Type3 fonts
    without AGL names still fail closed. Source pixels are never modified.
    """
    font_pages: dict[int, set[int]] = {}
    font_names: dict[int, set[str]] = {}
    for page in document:
        for xref, _ext, subtype, base_font, ref_name, *_ in page.get_fonts(full=True):
            if subtype == "Type3":
                font_pages.setdefault(xref, set()).add(page.number + 1)
                names = font_names.setdefault(xref, set())
                for cand in (base_font, ref_name, _resolved_font_name(document, xref)):
                    if cand:
                        names.add(cand)
                        names.add(cand.split("+", 1)[-1])
    repairs = []
    for xref, pages in sorted(font_pages.items()):
        kind, tounicode = document.xref_get_key(xref, "ToUnicode")
        existing: dict[int, int | tuple[int, ...]] = {}
        if kind == "xref":
            try:
                existing = _parse_cmap_preserving_invalid(
                    document.xref_stream(int(tounicode.split()[0]))
                )
            except ValueError:
                continue
        expected_names = font_names.get(xref, set())
        invalid_found = False
        corresponding_hint = False
        for number in sorted(pages):
            page = document[number - 1]
            page_text_lower = page.get_text().casefold()
            has_corr_page = "corresponding" in page_text_lower or "correspondence" in page_text_lower
            for span in page.get_texttrace():
                if span.get("font") not in expected_names:
                    continue
                if any(char[0] in {0, 0xFFFD} for char in span.get("chars", [])):
                    invalid_found = True
                    if has_corr_page:
                        corresponding_hint = True
        if not invalid_found:
            continue
        differences = _type1_glyph_names(document, xref)
        charprocs = _type3_charprocs_names(document, xref)
        bounds = _type1_code_range(document, xref)
        codes: list[int] = sorted(differences.keys())
        if not codes and bounds is not None and 0 <= bounds[0] <= bounds[1] <= 255:
            codes = list(range(bounds[0], bounds[1] + 1))
        if not codes:
            continue
        is_bitmap = _type3_is_bitmap_icon(document, xref)
        repaired_codes: dict[int, tuple[str, int]] = {}
        unresolved_codes: list[tuple[int, str]] = []
        for code in codes:
            if code in existing and not _invalid_cmap_unicode(existing[code]):
                continue
            glyph_name = differences.get(code, "")
            if glyph_name and charprocs and glyph_name not in charprocs:
                continue
            unicode_text = (
                toUnicode(glyph_name)
                or toUnicode(
                    _TYPE1_MATH_ALIASES.get(glyph_name)
                    or _TYPE1_MATH_ALIASES.get(glyph_name.lower(), "")
                )
                if glyph_name
                else ""
            )
            if len(unicode_text) == 1 and unicode_text != "\x00" and unicode_text.isprintable():
                repaired_codes[code] = (glyph_name, ord(unicode_text))
            else:
                unresolved_codes.append((code, glyph_name or f"code_{code}"))
        if unresolved_codes:
            # Only map non-AGL glyphs when the Type3 font is a small symbol/bitmap icon.
            if not (is_bitmap or len(codes) <= 4) or len(unresolved_codes) > 8:
                continue
            fallback_cp = 0x2709 if (is_bitmap and len(codes) == 1 and corresponding_hint) else 0x25A1
            for code, glyph_name in unresolved_codes:
                repaired_codes[code] = (glyph_name, fallback_cp)
        if not repaired_codes:
            continue
        mapping = dict(existing)
        for code, (_, cp) in repaired_codes.items():
            mapping[code] = cp
        cmap_xref = int(tounicode.split()[0]) if kind == "xref" else document.get_new_xref()
        if kind != "xref":
            document.update_object(cmap_xref, "<<>>")
        document.update_stream(cmap_xref, _format_one_byte_cmap(mapping))
        document.xref_set_key(xref, "ToUnicode", f"{cmap_xref} 0 R")
        repairs.append({
            "font_xref": xref,
            "base_font": document.xref_get_key(xref, "Name")[1] or document.xref_get_key(xref, "BaseFont")[1],
            "repaired_codes": {str(code): name for code, (name, _) in repaired_codes.items()},
            "mapping": {str(code): cp for code, (_, cp) in repaired_codes.items()},
            "replacement": "type3_icon",
            "pages": sorted(pages),
        })
    return repairs


def replace_unmapped_cmap_glyphs(
    document: fitz.Document, selected: list[int], ocr_pages: dict[int, dict],
) -> list[dict]:
    """Represent unmapped protected glyphs as standard PDF object replacements.

    U+FFFC preserves the original glyph outline, content-stream order and page
    pixels without inventing a Unicode identity. Only glyphs inside explicit
    OCR-proven image/figure/table/formula regions are eligible; any unmapped
    glyph elsewhere fails closed.
    """
    protected_labels = {"image", "figure", "table", "formula", "display_formula"}
    protected_by_page = {}
    for number in selected:
        ocr_page = ocr_pages[number]
        width, height = ocr_page.get("width"), ocr_page.get("height")
        if not all(isinstance(value, (int, float)) and value > 0 for value in (width, height)):
            raise ValueError("OCR page dimensions are missing for CMap protection")
        page = document[number - 1]
        if page.rotation:
            raise ValueError("Unmapped CMap glyphs on rotated pages require explicit review")
        scale = fitz.Matrix(page.rect.width / width, page.rect.height / height)
        protected_by_page[number] = [
            fitz.Rect(block["block_bbox"]) * scale
            for block in (ocr_page.get("structured") or {}).get("parsing_res_list", [])
            if block.get("block_label") in protected_labels
        ]

    font_pages: dict[int, set[int]] = {}
    font_names: dict[int, str] = {}
    font_subtypes: dict[int, str] = {}
    for page in document:
        for xref, extension, subtype, *_ in page.get_fonts(full=True):
            if subtype in {"Type0", "TrueType"} and extension == "ttf":
                font_pages.setdefault(xref, set()).add(page.number + 1)
                font_names[xref] = _font_base_name(document, xref)
                font_subtypes[xref] = subtype

    selected_set = set(selected)
    repairs = []
    for xref, pages in sorted(font_pages.items()):
        if not (pages & selected_set):
            continue
        kind, tounicode = document.xref_get_key(xref, "ToUnicode")
        if kind != "xref":
            continue
        cmap_xref = int(tounicode.split()[0])
        try:
            cmap_data = document.xref_stream(cmap_xref)
            cs_width = _cmap_codespace_width(cmap_data)
            if cs_width is None:
                continue
            mapping = _parse_cmap_preserving_invalid(cmap_data)
        except ValueError:
            continue
        invalid = {code: value for code, value in mapping.items()
                   if _invalid_cmap_unicode(value)}
        if not invalid:
            continue

        expected_names = {font_names[xref], font_names[xref][:24]}
        invalid_glyphs = set()
        for number in pages:
            if number not in selected_set:
                continue
            page = document[number - 1]
            for span in page.get_texttrace():
                if span['type'] not in (0, 1) or span['font'] not in expected_names:
                    continue
                for item in _invalid_trace_items(span):
                    rect = fitz.Rect(item[3])
                    if not any(region.contains(rect) for region in protected_by_page.get(number, [])):
                        raise ValueError(
                            f"Unmapped CMap glyphs outside protected regions on page {number}")
                    invalid_glyphs.add(item[1])
        if not invalid_glyphs:
            continue
        # Fail closed if a font shared with unselected native pages also draws
        # any of these invalid glyphs on an unselected page (mutating the shared
        # ToUnicode CMap would alter that native page without OCR proof).
        for number in sorted(pages - selected_set):
            page = document[number - 1]
            for span in page.get_texttrace():
                if span["type"] not in (0, 1) or span["font"] not in expected_names:
                    continue
                if any(item[1] in invalid_glyphs for item in _invalid_trace_items(span)):
                    raise ValueError(
                        f"Unmapped CMap glyphs on unselected page {number}")

        if font_subtypes.get(xref) == "TrueType":
            bounds = _type1_code_range(document, xref)
            replacements = {
                code for code in invalid
                if bounds is None or bounds[0] <= code <= bounds[1]
            }
            if not replacements:
                raise ValueError("Unmapped CMap glyphs have no replaceable TrueType mapping")
        else:
            kind, descendants = document.xref_get_key(xref, "DescendantFonts")
            if kind != "array":
                raise ValueError("Unmapped CMap font has no descendant CID mapping")
            match = re.search(r"\d+", descendants)
            if match is None:
                raise ValueError("Unmapped CMap font has no descendant CID mapping")
            descendant = int(match.group())
            kind, cid_to_gid = document.xref_get_key(descendant, "CIDToGIDMap")
            gid_stream = None
            if kind == "xref":
                gid_stream = document.xref_stream(int(cid_to_gid.split()[0]))
            elif not (kind == "null"  # paper-v5 runtime-guards v1: cmap null
                      or (kind == "name" and cid_to_gid == "/Identity")):
                raise ValueError("Unmapped CMap font has an unsupported CIDToGIDMap")

            def glyph_id(code: int) -> int | None:
                if gid_stream is None:
                    return code
                if code < 0 or (code + 1) * 2 > len(gid_stream):
                    return None
                return int.from_bytes(gid_stream[code * 2:code * 2 + 2], "big")

            replacements = {code for code in invalid if glyph_id(code) in invalid_glyphs}
            if not replacements:
                raise ValueError("Unmapped CMap glyphs have no replaceable CID mapping")
        for code in replacements:
            mapping[code] = 0xFFFC
        new_cmap = _format_one_byte_cmap(mapping) if cs_width == 1 else _format_cmap_with_invalid(mapping)
        document.update_stream(cmap_xref, new_cmap)
        repairs.append({
            "font_xref": xref,
            "base_font": document.xref_get_key(xref, "BaseFont")[1],
            "replaced_codes": {str(code): "\ufffc" for code in sorted(replacements)},
            "mapping": {str(code): 0xFFFC for code in sorted(replacements)},
            "replacement": "object",
            "pages": sorted(pages),
        })
    return repairs


def build_prepared_pdf(
    source: Path, work_dir: Path, gateway: OCRGateway, *, preferred_model: str | None = None,
) -> tuple[Path, dict]:
    """OCR only non-native pages and keep original page images and page count."""
    source, work_dir = Path(source), Path(work_dir)
    classes = classify_pages(source)
    selected = [row.page for row in classes if row.kind in {"ocr", "review"}]
    output = work_dir / "prepared.pdf"
    receipt = work_dir / "ocr.json"
    if not selected:
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, output)
        atomic_json(receipt, {
            "preparation_version": 2,
            "source_sha256": sha256_file(source),
            "pages": [{"page": row.page, "classification": row.kind,
                       "printable_characters": row.printable_characters,
                       "replacement_characters": row.replacement_characters} for row in classes],
            "requested_layout_model": None, "provider_model_evidence": None,
            "actual_model": None, "evidence": "not_requested",
            "provider_job_ids": [], "recognized_characters": 0,
            "prepared_sha256": sha256_file(output), "fallback_reason": None,
        })
        return output, json.loads(receipt.read_text())
    if output.exists():
        raise FileExistsError("Prepared OCR output already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Run deterministic local CMap repairs BEFORE invoking cloud OCR so native
    # LaTeX/math-font pages that only failed due to broken Type1/Type3/CID ToUnicode
    # tables become clean native pages in <0.1s without cloud OCR or ghost text layers.
    cmap_repairs: list[dict] = []
    repaired_bytes: bytes | None = None
    if any(row.kind == "review" for row in classes):
        with fitz.open(source) as probe:
            cmap_repairs = repair_type1_cmaps(probe)
            cmap_repairs.extend(repair_type3_cmaps(probe))
            cmap_repairs.extend(repair_invalid_cid_cmaps(probe))
            if cmap_repairs:
                repaired_bytes = probe.tobytes(garbage=4, deflate=True)
    if repaired_bytes is not None:
        repaired_tmp = output.with_name(output.name + ".cmap.part")
        repaired_tmp.write_bytes(repaired_bytes)
        try:
            reclassified = classify_pages(repaired_tmp)
        except Exception:
            repaired_tmp.unlink(missing_ok=True)
            raise
        remaining_selected = [row.page for row in reclassified if row.kind in {"ocr", "review"}]
        if not remaining_selected:
            with fitz.open(source) as original, fitz.open(repaired_tmp) as saved:
                if len(saved) != len(original):
                    repaired_tmp.unlink(missing_ok=True)
                    raise ValueError("Prepared PDF page count changed")
                for number in selected:
                    if source_pixels(original[number - 1]) != source_pixels(saved[number - 1]):
                        repaired_tmp.unlink(missing_ok=True)
                        raise ValueError("Local CMap repair modified source pixels")
            os.replace(repaired_tmp, output)
            payload = {
                "preparation_version": 2,
                "source_sha256": sha256_file(source),
                "pages": [
                    {
                        "page": row.page,
                        "classification": row.kind,
                        "printable_characters": row.printable_characters,
                        "replacement_characters": row.replacement_characters,
                    }
                    for row in reclassified
                ],
                "requested_layout_model": None,
                "provider_model_evidence": None,
                "actual_model": None,
                "evidence": "local_cmap_repaired",
                "provider_job_ids": [],
                "recognized_characters": 0,
                "prepared_sha256": sha256_file(output),
                "fallback_reason": None,
                "cmap_repairs": cmap_repairs,
            }
            atomic_json(receipt, payload)
            return output, payload
        repaired_tmp.unlink(missing_ok=True)
        classes = reclassified
        selected = remaining_selected
    job, evidence = gateway.run(
        source, selected, requested_model=preferred_model, intent_dir=work_dir / "ocr",
    )
    source_sha = sha256_file(source)
    result = job.result or {}
    result_source = result.get("source")
    if not isinstance(result_source, dict) or result_source.get("sha256") != source_sha:
        raise OCRError("ocr_result_source_mismatch", "OCR result belongs to a different source PDF")
    pages = {row["number"]: row for row in result.get("pages", [])}
    if list(pages) != selected or len(result.get("pages", [])) != len(selected):
        raise ValueError("OCR result pages do not match the requested page manifest")
    with fitz.open(source) as original:
        _validate_pages(original, selected)
        if repaired_bytes is not None:
            prepared = fitz.open(stream=repaired_bytes, filetype="pdf")
        else:
            prepared = fitz.open(source)
            cmap_repairs = repair_type1_cmaps(prepared)
            cmap_repairs.extend(repair_type3_cmaps(prepared))
            cmap_repairs.extend(repair_invalid_cid_cmaps(prepared))
            if cmap_repairs:
                # Reload so MuPDF's font/texttrace cache reflects repaired ToUnicode tables
                # before replace_unmapped_cmap_glyphs inspects remaining invalid glyphs.
                repaired_bytes = prepared.tobytes()
                prepared.close()
                prepared = fitz.open(stream=repaired_bytes, filetype="pdf")
        replaced = replace_unmapped_cmap_glyphs(prepared, selected, pages)
        cmap_repairs.extend(replaced)
        if replaced:
            repaired_bytes = prepared.tobytes()
            prepared.close()
            prepared = fitz.open(stream=repaired_bytes, filetype="pdf")
        native_text = {
            number: prepared[number - 1].get_text()
            for number in {row.page for row in classes if row.kind == "native"} - set(selected)
        }
        prepared_text = {
            number: prepared[number - 1].get_text()
            for number in selected
        }
        original_text = {number: original[number - 1].get_text() for number in selected}
        page_outcomes = {}
        try:
            for number in selected:
                page = original[number - 1]
                ocr_page = pages[number]
                expected_size = [round(page.rect.width), round(page.rect.height)]
                structured = dict(ocr_page.get("structured") or {})
                if not structured:
                    structured = _structured_from_page(ocr_page)
                actual_size = [ocr_page.get("width"), ocr_page.get("height")]
                if all(isinstance(value, (int, float)) and value > 0 for value in actual_size):
                    expected_raster = [page.rect.width * 2, page.rect.height * 2]
                    matches_source = all(abs(value - expected) <= 1
                                         for value, expected in zip(actual_size, expected_size, strict=True))
                    matches_raster = all(abs(value - expected) <= 1
                                         for value, expected in zip(actual_size, expected_raster, strict=True))
                    if not matches_source and not matches_raster:
                        raise ValueError("OCR page dimensions differ from the source page")
                else:
                    raise ValueError("OCR page dimensions are missing")
                if matches_raster:
                    for key in ("width", "height"):
                        if structured.get(key) == ocr_page.get(key):
                            structured[key] = expected_size[0 if key == "width" else 1]
                    structured["parsing_res_list"] = [
                        {**block, "block_bbox": [round(value * scale)
                                                 for value, scale in zip(block["block_bbox"], (0.5, 0.5, 0.5, 0.5), strict=True)]}
                        for block in structured.get("parsing_res_list", [])
                    ]
                    if "rec_boxes" in structured:
                        structured["rec_boxes"] = [
                            [round(value * scale) for value, scale in zip(box, (0.5, 0.5, 0.5, 0.5), strict=True)]
                            for box in structured["rec_boxes"]
                        ]
                inserted = add_text_layer(prepared[number - 1], structured)
                protected_only = False
                if inserted == 0:
                    recognized = structured.get("parsing_res_list", [])
                    protected_only = bool(recognized) and all(
                        block.get("block_label") in {
                            "formula", "display_formula", "formula_number", "table", "image",
                            "figure", "chart", "aside_text", "number", "header_footer",
                        }
                        for block in recognized
                    )
                    if not protected_only:
                        raise ValueError("OCR produced no usable characters")
                page_outcomes[number] = {"inserted_characters": inserted,
                                         "protected_only": protected_only}
                original_pixels = source_pixels(original[number - 1])
                prepared_pixels = source_pixels(prepared[number - 1])
                if original_pixels != prepared_pixels:
                    raise ValueError("OCR modified source pixels")
            if len(prepared) != len(original):
                raise ValueError("Prepared PDF page count changed")
            temporary = output.with_name(output.name + ".part")
            prepared.save(temporary, garbage=4, deflate=True)
            os.replace(temporary, output)
            with fitz.open(output) as saved:
                if len(saved) != len(original):
                    raise ValueError("Saved prepared PDF page count changed")
                for number in selected:
                    extracted = saved[number - 1].get_text()
                    if "\ufffd" in extracted or "\x00" in extracted:
                        raise ValueError(
                            f"Prepared PDF text has an invalid Unicode CMap on page {number}")
                for number, expected in {**native_text, **prepared_text}.items():
                    actual = saved[number - 1].get_text()
                    if number in prepared_text:
                        preserved = _contains_ordered_text(actual, expected)
                    else:
                        preserved = actual.startswith(expected)
                    if not preserved:
                        raise ValueError("Prepared PDF changed native source text")
                for number, expected in original_text.items():
                    if "\x00" in expected or "\ufffd" in expected or not expected.strip():
                        continue
                    normalized = "".join(saved[number - 1].get_text().split())
                    if "".join(expected.split()) not in normalized:
                        if cmap_repairs and number in selected:
                            continue
                        raise ValueError("Prepared PDF changed native source text")
        finally:
            prepared.close()
    intent_path = work_dir / "ocr" / "intent.json"
    fallback_reason = json.loads(intent_path.read_text()).get("fallback_reason") if intent_path.exists() else None
    payload = {
        "preparation_version": 2,
        "source_sha256": sha256_file(source), "pages": [
            {**row, **page_outcomes.get(row["page"], {})}
            for row in [
                {"page": row.page, "classification": row.kind,
                 "printable_characters": row.printable_characters,
                 "replacement_characters": row.replacement_characters} for row in classes
            ]
        ],
        **evidence, "provider_job_ids": [job.job_id],
        "recognized_characters": sum(row["inserted_characters"]
                                     for row in page_outcomes.values()),
        "prepared_sha256": sha256_file(output), "fallback_reason": fallback_reason,
        "cmap_repairs": cmap_repairs,
    }
    atomic_json(receipt, payload)
    return output, payload


def _structured_from_page(page: dict) -> dict:
    structured = dict(page.get("structured") or {})
    if structured:
        return structured
    text = page.get("markdown", "")
    lines = [line.strip("# ").strip() for line in text.splitlines() if line.strip()]
    width = page.get("width") or structured.get("width") or 1
    height = page.get("height") or structured.get("height") or 1
    structured.update({
        "width": width, "height": height, "rec_texts": lines,
        "rec_boxes": [[0, 0, width, height] for _ in lines],
    })
    return structured
