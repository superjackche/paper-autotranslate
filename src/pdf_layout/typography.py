"""Deterministic source-font reuse and target-font correspondence for BabelDOC."""

from __future__ import annotations

import hashlib
import io
import json
import re
import unicodedata
import weakref
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pymupdf as fitz

_SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")
_SANS_MARKERS = (
    "sans",
    "helvetica",
    "arial",
    "nimbussan",
    "dejavusans",
    "notosans",
    "ibmplexsans",
    "roboto",
    "opensans",
    "lato",
    "inter",
    "sourcehansans",
)
_SERIF_MARKERS = (
    "serif",
    "times",
    "roman",
    "nimbusroman",
    "palatino",
    "garamond",
    "georgia",
    "cambria",
    "minion",
    "sourcehanserif",
    "notoserif",
)
_MONO_MARKERS = ("mono", "courier", "inconsolata", "consolas", "menlo", "code")
_SCRIPT_MARKERS = ("script", "hand", "kai", "klee", "maruburi", "comic")
PROVENANCE_SHA256 = "6edb7cdeddc2775f73320665e5ba3438e9c5292ce5fa9119affd2790e9c0050a"


def _normalized_font_name(name):
    return _SUBSET_PREFIX.sub("", name or "").replace(" ", "").replace("-", "").lower()


def _is_cjk(char):
    code = ord(char)
    return (
        0x2E80 <= code <= 0x9FFF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
        or 0xFF00 <= code <= 0xFFEF
        or 0x20000 <= code <= 0x323AF
    )


@dataclass(frozen=True)
class FontStyle:
    bold: bool = False
    italic: bool = False
    monospaced: bool = False
    serif: bool = True
    script: bool = False


def classify_font(name, face=None, ttfont=None):
    """Classify a font without trusting PyMuPDF's unreliable serif flag for subsets."""
    normalized = _normalized_font_name(name)
    bold = bool(face and face.is_bold)
    italic = bool(face and face.is_italic)
    monospaced = bool(face and face.is_monospaced)
    if any(marker in normalized for marker in _MONO_MARKERS):
        monospaced = True
    if any(marker in normalized for marker in _SCRIPT_MARKERS):
        script = True
    else:
        script = False
    if "bold" in normalized or "black" in normalized or "heavy" in normalized:
        bold = True
    if "italic" in normalized or "oblique" in normalized:
        italic = True
    if ttfont is not None:
        try:
            if ttfont["OS/2"].usWeightClass >= 600:
                bold = True
        except Exception:
            pass
        try:
            family = ttfont["OS/2"].panose.bFamilyType
            serif_style = ttfont["OS/2"].panose.bSerifStyle
            # PANOSE Latin text: 11–15 are sans-serif; 2–10 are serif styles.
            if family == 2 and 11 <= serif_style <= 15:
                serif = False
            elif family == 2 and 2 <= serif_style <= 10:
                serif = True
            else:
                serif = not any(marker in normalized for marker in _SANS_MARKERS)
        except Exception:
            serif = not any(marker in normalized for marker in _SANS_MARKERS)
    else:
        serif = (
            bool(face.is_serif)
            if face is not None
            else not any(marker in normalized for marker in _SANS_MARKERS)
        )
    if any(marker in normalized for marker in _SANS_MARKERS):
        serif = False
    elif any(marker in normalized for marker in _SERIF_MARKERS):
        serif = True
    return FontStyle(bold, italic, monospaced, serif, script)


def _embedding_allowed(ttfont):
    try:
        fs_type = int(ttfont["OS/2"].fsType)
    except (KeyError, TypeError, ValueError):
        return False
    # The native writer subsets fonts. Restricted, bitmap-only and no-subsetting
    # licenses therefore cannot be reused safely in this pipeline.
    return not fs_type & 0x0302


def _equivalent_glyph_id(has_glyph, code):
    glyph = has_glyph(code)
    if glyph:
        return glyph
    char = chr(code)
    for form in (
        unicodedata.normalize("NFKC", char),
        unicodedata.normalize("NFD", char),
    ):
        if len(form) == 1 and form != char:
            glyph = has_glyph(ord(form))
            if glyph:
                return glyph
    return 0


def _has_equivalent_glyph(has_glyph, code):
    return bool(_equivalent_glyph_id(has_glyph, code))


class SourceFont:
    def __init__(self, font_id, name, data, style):
        self.font_id = font_id
        self.name = name
        self.data = data
        self.style = style
        self.face = fitz.Font(fontbuffer=data)
        self.face.font_id = font_id
        self.face.encoding_length = 2
        self.face.ascent_fontmap = self.face.ascender * 1000
        self.face.descent_fontmap = self.face.descender * 1000
        original_has_glyph = self.face.has_glyph
        self.face.has_glyph = lru_cache(maxsize=4096)(
            lambda code: _equivalent_glyph_id(original_has_glyph, code)
        )
        self.has_glyph = self.face.has_glyph

    def covers(self, char):
        return bool(self.has_glyph(ord(char)))


class FontCatalog:
    def __init__(self):
        self.by_xref = {}
        self.by_il_id = {}
        self.styles = {}
        self._target_cache = {}
        self._mono_loaded = weakref.WeakSet()

    def add(self, xref_id, il_font_id, source_font):
        if xref_id is not None:
            self.by_xref[xref_id] = source_font
        if il_font_id:
            self.by_il_id[il_font_id] = source_font
        self.styles[il_font_id or xref_id] = source_font.style

    def source_font(self, original_font):
        if isinstance(original_font, dict):
            return None
        xref_id = getattr(original_font, "xref_id", None)
        il_id = getattr(original_font, "font_id", None)
        return self.by_xref.get(xref_id) or self.by_il_id.get(il_id)

    def style_for(self, original_font):
        source = self.source_font(original_font)
        if source:
            return source.style
        il_id = getattr(original_font, "font_id", None)
        if il_id in self.styles:
            return self.styles[il_id]
        name = getattr(original_font, "name", "") or ""
        classified = classify_font(name)
        normalized = _normalized_font_name(name)
        serif = (
            classified.serif
            if any(marker in normalized for marker in _SANS_MARKERS + _SERIF_MARKERS)
            else bool(getattr(original_font, "serif", True))
        )
        return FontStyle(
            bold=bool(getattr(original_font, "bold", False)) or classified.bold,
            italic=bool(getattr(original_font, "italic", False)) or classified.italic,
            monospaced=bool(getattr(original_font, "monospace", False))
            or classified.monospaced,
            serif=serif,
            script=classified.script,
        )

    def _load_mono_fonts(self, mapper):
        if mapper in self._mono_loaded:
            return
        root = (Path(__file__).resolve().parent / "assets").resolve()
        manifest = root / "provenance.json"
        if hashlib.sha256(manifest.read_bytes()).hexdigest() != PROVENANCE_SHA256:
            raise ValueError("Bundled font provenance hash mismatch")
        provenance = json.loads(manifest.read_text())
        for row in provenance["files"]:
            path = (root / row["file"]).resolve()
            if path.parent != root or path.suffix != ".ttf" or not path.is_file():
                raise ValueError("Invalid bundled font asset path: " + row["file"])
            if hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
                raise ValueError("Monospaced font asset hash mismatch: " + path.name)
            font = fitz.Font(fontfile=str(path))
            font.font_id = path.name
            font.encoding_length = 2
            font.ascent_fontmap = font.ascender * 1000
            font.descent_fontmap = font.descender * 1000
            font.has_glyph = lru_cache(maxsize=4096)(font.has_glyph)
            font.char_lengths = lru_cache(maxsize=4096)(font.char_lengths)
            mapper.fonts[font.font_id] = font
            mapper.fontid2font[font.font_id] = font
            mapper.fontid2fontpath[font.font_id] = path
        self._mono_loaded.add(mapper)

    def map(self, mapper, original_font, char):
        self._load_mono_fonts(mapper)
        source = self.source_font(original_font)
        if source and source.covers(char):
            return source.face
        style = self.style_for(original_font)
        key = (style, char)
        if key not in self._target_cache:
            self._target_cache[key] = _map_target(mapper, style, char)
        return self._target_cache[key]

    def embed(self, mapper, doc_zh, il):
        from babeldoc.format.pdf.document_il import il_version_1

        reusable_ids = {font.font_id for font in self.by_xref.values()}
        used = set()
        for page in il.page:
            for char in page.pdf_character:
                if char.pdf_style and char.pdf_style.font_id in reusable_ids:
                    used.add(char.pdf_style.font_id)
            for paragraph in page.pdf_paragraph:
                for composition in paragraph.pdf_paragraph_composition:
                    char = composition.pdf_character
                    if (
                        char
                        and char.pdf_style
                        and char.pdf_style.font_id in reusable_ids
                    ):
                        used.add(char.pdf_style.font_id)
        fonts = list(
            {
                font.font_id: font
                for font in self.by_xref.values()
                if font.font_id in used
            }.values()
        )
        if not fonts:
            return
        xrefs = {}
        for font in fonts:
            if font.font_id not in xrefs:
                xrefs[font.font_id] = doc_zh[0].insert_font(
                    fontname=font.font_id, fontbuffer=font.data
                )
        _install_font_resources(doc_zh, xrefs)
        metadata = [
            il_version_1.PdfFont(
                name=font.name,
                font_id=font.font_id,
                xref_id=xrefs[font.font_id],
                encoding_length=2,
                bold=font.style.bold,
                italic=font.style.italic,
                monospace=font.style.monospaced,
                serif=font.style.serif,
                ascent=font.face.ascent_fontmap,
                descent=font.face.descent_fontmap,
            )
            for font in fonts
        ]
        for page in il.page:
            page.pdf_font.extend(metadata)
            for xobj in page.pdf_xobject:
                xobj.pdf_font.extend(metadata)


def _install_font_resources(doc, xrefs):
    for xref in range(1, doc.xref_length()):
        for prefix in ("Resources/", ""):
            try:
                kind, value = doc.xref_get_key(xref, prefix + "Font")
                if kind == "xref":
                    resource_xref = int(re.search(r"(\d+) 0 R", value).group(1))
                    xref = resource_xref
                    prefix = ""
                    kind, value = "dict", doc.xref_object(xref)
                if kind != "dict":
                    continue
                for name, font_xref in xrefs.items():
                    if doc.xref_get_key(xref, name)[0] == "null":
                        doc.xref_set_key(xref, name, f"{font_xref} 0 R")
            except Exception:
                continue


def _font_name(font):
    return str(getattr(font, "font_id", ""))


def _map_target(mapper, style, char):
    cjk = _is_cjk(char)
    normal = list(mapper.normal_fonts)
    fallback = list(mapper.fallback_fonts)
    script = list(mapper.script_fonts)

    def matches(font):
        name = _font_name(font).lower()
        if bool(font.is_bold) != style.bold:
            return False
        if style.monospaced and not cjk:
            return (
                any(marker in name for marker in _MONO_MARKERS)
                and bool(font.is_italic) == style.italic
            )
        if cjk:
            if style.script:
                return any(
                    marker in name for marker in ("kai", "klee", "maruburi", "lxgw")
                )
            # Chinese has no true italic face in the bundled family. Keep the
            # correct family/weight instead of turning every italic into Kai.
            return "lxgw" not in name and "klee" not in name and "maruburi" not in name
        if style.italic:
            return bool(font.is_italic)
        return not bool(font.is_italic)

    def family_matches(font):
        name = _font_name(font).lower()
        if style.monospaced:
            return True
        if style.serif:
            return "serif" in name or "roman" in name or "times" in name
        return "sans" in name or "helvetica" in name or "arial" in name

    ordered = []
    if style.monospaced and not cjk:
        ordered.extend(
            font
            for font in mapper.fonts.values()
            if any(marker in _font_name(font).lower() for marker in _MONO_MARKERS)
        )
    elif style.script and not style.italic:
        ordered.extend(script)
    elif style.italic and not cjk:
        ordered.extend(script)
    ordered.extend(normal)
    ordered.extend(fallback)
    ordered.extend(mapper.fonts.values())
    seen = set()
    for font in ordered:
        name = _font_name(font)
        if name in seen or not font.has_glyph(ord(char)):
            continue
        seen.add(name)
        if matches(font) and family_matches(font):
            return font
    for font in ordered:
        name = _font_name(font)
        if name in seen or not font.has_glyph(ord(char)):
            continue
        seen.add(name)
        if matches(font):
            return font
    for require_weight in (True, False):
        for font in ordered:
            name = _font_name(font)
            if name in seen or not font.has_glyph(ord(char)):
                continue
            if require_weight and bool(font.is_bold) != style.bold:
                continue
            seen.add(name)
            return font
    return None


def build_font_catalog(config, document, source):
    """Capture reusable source fonts once per immutable translation config."""
    from cmap_repair import register_cmap_font_name
    from fontTools.ttLib import TTFont

    catalog = FontCatalog()
    seen = set()
    reusable = {}
    for page in document.page:
        fonts = list(page.pdf_font)
        for xobj in page.pdf_xobject:
            fonts.extend(xobj.pdf_font)
        for font in fonts:
            xref_id = getattr(font, "xref_id", None)
            il_id = getattr(font, "font_id", None)
            key = (xref_id, il_id)
            if key in seen or xref_id is None:
                continue
            seen.add(key)
            try:
                name, extension, _kind, data = source.extract_font(xref_id)
            except Exception:
                continue
            if not data or extension not in ("ttf", "otf"):
                continue
            try:
                ttfont = TTFont(io.BytesIO(data), lazy=True)
                if not _embedding_allowed(ttfont):
                    continue
                face = fitz.Font(fontbuffer=data)
                style = classify_font(name, face, ttfont)
                ttfont.close()
                register_cmap_font_name(name)
                digest = hashlib.sha256(data).hexdigest()[:12]
                source_font = reusable.get(digest)
                if source_font is None:
                    safe_name = re.sub(
                        r"[^A-Za-z0-9_]+", "_", _SUBSET_PREFIX.sub("", name)
                    )[:40]
                    font_id = f"ZoteroSrc_{safe_name}_{digest}"
                    source_font = SourceFont(font_id, name, data, style)
                    reusable[digest] = source_font
            except Exception:
                continue
            catalog.add(xref_id, il_id, source_font)
    config._zotero_font_catalog = catalog
    return catalog


def install_typography():
    from babeldoc.assets.embedding_assets_metadata import FONT_NAMES
    from babeldoc.format.pdf.document_il.utils.fontmap import FontMapper
    from cmap_repair import install_cmap_repair

    names = set(FONT_NAMES)
    for path in (Path(__file__).resolve().parent / "assets").glob("*.ttf"):
        names.add(path.name)
    install_cmap_repair(names)

    if getattr(FontMapper, "_zotero_typography", False):
        return
    original_map = FontMapper.map
    original_add_font = FontMapper.add_font

    def map_font(self, original_font, char_unicode):
        catalog = getattr(self.translation_config, "_zotero_font_catalog", None)
        if catalog is not None:
            mapped = catalog.map(self, original_font, char_unicode)
            if mapped is not None:
                return mapped
        return original_map(self, original_font, char_unicode)

    def add_font(self, doc_zh, il):
        catalog = getattr(self.translation_config, "_zotero_font_catalog", None)
        if catalog is not None:
            catalog._load_mono_fonts(self)
        original_add_font(self, doc_zh, il)
        if catalog is not None:
            catalog.embed(self, doc_zh, il)

    FontMapper.map = map_font
    FontMapper.add_font = add_font
    FontMapper._zotero_typography = True
