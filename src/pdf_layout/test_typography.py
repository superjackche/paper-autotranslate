import hashlib
import json
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

import pymupdf as fitz
from typography import (
    FontCatalog,
    FontStyle,
    SourceFont,
    _embedding_allowed,
    _equivalent_glyph_id,
    _has_equivalent_glyph,
    _map_target,
    build_font_catalog,
    classify_font,
)


def target_font(font_id, bold=False, italic=False, serif=True, chars=("A", "B", "中")):
    font = NS(
        font_id=font_id,
        is_bold=bold,
        is_italic=italic,
        is_monospaced="Mono" in font_id,
        is_serif=serif,
    )
    font.has_glyph = lambda code: chr(code) in chars
    return font


class Mapper:
    pass


def mapper():
    mono = NS(
        font_id="DejaVuSansMono-Regular.ttf",
        is_bold=False,
        is_italic=False,
        is_monospaced=True,
        is_serif=False,
    )
    mono.has_glyph = lambda code: chr(code) in ("A", "B")
    result = Mapper()
    result.normal_fonts = [
        target_font("SourceHanSerifCN-Regular.ttf"),
        target_font("SourceHanSerifCN-Bold.ttf", bold=True),
        target_font("SourceHanSansCN-Regular.ttf", serif=False),
        target_font("SourceHanSansCN-Bold.ttf", bold=True, serif=False),
    ]
    result.fallback_fonts = [target_font("Fallback-Regular.ttf")]
    result.script_fonts = [
        target_font("LXGWWenKai-Regular.ttf", serif=False),
        target_font("NotoSerif-Italic.ttf", italic=True),
    ]
    result.fonts = {mono.font_id: mono}
    result.fontid2font = {mono.font_id: mono}
    result.fontid2fontpath = {mono.font_id: Path("unused.ttf")}
    return result


class FontClassificationTests(unittest.TestCase):
    def test_compressed_family_names_override_unreliable_engine_flags(self):
        self.assertFalse(classify_font("NimbusSanL-Bold").serif)
        self.assertTrue(classify_font("NimbusSanL-Bold").bold)
        self.assertTrue(classify_font("NimbusRomNo9L-Regu").serif)
        self.assertTrue(classify_font("Inconsolatazi4-Regular").monospaced)
        self.assertTrue(classify_font("DejaVuSans-Oblique").italic)
        self.assertTrue(classify_font("LXGWWenKaiGB-Regular").script)

    def test_original_latin_runs_reuse_embedded_face(self):
        source = fitz.open()
        page = source.new_page()
        page.insert_font(
            fontname="SourceEmbed",
            fontfile="src/pdf_layout/assets/DejaVuSansMono-Regular.ttf",
        )
        page.insert_text((30, 50), "Original ABC", fontname="SourceEmbed", fontsize=12)
        xref = page.get_fonts(full=True)[0][0]
        il_font = NS(
            font_id="embed",
            name="DejaVu Sans Mono Book",
            xref_id=xref,
            bold=False,
            italic=False,
            monospace=False,
            serif=True,
        )
        document = NS(page=[NS(pdf_font=[il_font], pdf_xobject=[])])
        catalog = build_font_catalog(NS(), document, source)
        face = catalog.map(mapper(), il_font, "A")
        self.assertTrue(face.font_id.startswith("ZoteroSrc_DejaVu_Sans_Mono_Book_"))
        self.assertFalse(
            catalog.map(mapper(), il_font, "中").font_id.startswith("ZoteroSrc_")
        )

    def test_source_catalog_reuses_identical_font_bytes(self):
        source = fitz.open()
        page = source.new_page()
        page.insert_font(
            fontname="SourceEmbed",
            fontfile="src/pdf_layout/assets/DejaVuSansMono-Regular.ttf",
        )
        xref = page.get_fonts(full=True)[0][0]
        document = NS(
            page=[
                NS(
                    pdf_font=[
                        NS(font_id="one", name="DejaVu Sans Mono Book", xref_id=xref),
                        NS(font_id="two", name="DejaVu Sans Mono Book", xref_id=xref),
                    ],
                    pdf_xobject=[],
                )
            ]
        )
        catalog = build_font_catalog(NS(), document, source)
        self.assertEqual(len(set(catalog.by_xref.values())), 1)

    def test_target_mapping_preserves_style_for_latin_and_cjk(self):
        cases = [
            (FontStyle(serif=True), "A", "SourceHanSerifCN-Regular.ttf"),
            (FontStyle(serif=True), "中", "SourceHanSerifCN-Regular.ttf"),
            (FontStyle(serif=False), "中", "SourceHanSansCN-Regular.ttf"),
            (FontStyle(serif=False, bold=True), "中", "SourceHanSansCN-Bold.ttf"),
            (FontStyle(serif=True, italic=True), "A", "NotoSerif-Italic.ttf"),
            (FontStyle(serif=True, italic=True), "中", "SourceHanSerifCN-Regular.ttf"),
        ]
        for style, char, expected in cases:
            with self.subTest(style=style, char=char):
                self.assertEqual(_map_target(mapper(), style, char).font_id, expected)

    def test_bundled_mono_fonts_cover_latin_not_cjk(self):
        root = Path(__file__).parent / "assets"
        for path in sorted(root.glob("*.ttf")):
            font = fitz.Font(fontfile=str(path))
            self.assertTrue(font.is_monospaced, path.name)
            self.assertTrue(font.has_glyph(ord("A")), path.name)
            self.assertTrue(font.has_glyph(ord("∑")), path.name)
            self.assertFalse(font.has_glyph(ord("中")), path.name)

    def test_bundled_mono_faces_match_weight_and_slant(self):
        root = Path(__file__).parent / "assets"
        for suffix, bold, italic in [
            ("Regular", False, False),
            ("Bold", True, False),
            ("Oblique", False, True),
            ("BoldOblique", True, True),
        ]:
            path = root / f"DejaVuSansMono-{suffix}.ttf"
            target = NS(
                font_id=path.name,
                is_bold=bold,
                is_italic=italic,
                is_monospaced=True,
                is_serif=False,
            )
            target.has_glyph = lambda code: True
            engine = mapper()
            engine.fonts = {path.name: target}
            engine.normal_fonts = []
            engine.fallback_fonts = []
            engine.script_fonts = []
            mapped = _map_target(
                engine,
                FontStyle(bold=bold, italic=italic, monospaced=True, serif=False),
                "A",
            )
            self.assertEqual(mapped.font_id, path.name)

    def test_equivalent_unicode_uses_available_canonical_glyph(self):
        self.assertEqual(
            _equivalent_glyph_id(lambda code: 42 if code == 0x8C48 else 0, 0xF900), 42
        )
        self.assertEqual(
            _equivalent_glyph_id(lambda code: 42 if code == 0x8C48 else 0, 0x4E2D), 0
        )
        self.assertTrue(_has_equivalent_glyph(lambda code: code == 0x8C48, 0xF900))
        self.assertFalse(_has_equivalent_glyph(lambda code: code == 0x8C48, 0x4E2D))

    def test_final_fallback_keeps_requested_weight(self):
        engine = mapper()
        engine.fonts = {
            "Serif-Regular.ttf": target_font("Serif-Regular.ttf", chars=("∑",)),
            "Serif-Bold.ttf": target_font("Serif-Bold.ttf", bold=True, chars=("∑",)),
        }
        engine.normal_fonts = list(engine.fonts.values())
        engine.fallback_fonts = []
        engine.script_fonts = []
        mapped = _map_target(engine, FontStyle(bold=True), "∑")
        self.assertEqual(mapped.font_id, "Serif-Bold.ttf")

    def test_asset_provenance_hashes_match(self):
        root = Path(__file__).parent / "assets"
        provenance = json.loads((root / "provenance.json").read_text())
        self.assertEqual(
            hashlib.sha256((root / "provenance.json").read_bytes()).hexdigest(),
            "6edb7cdeddc2775f73320665e5ba3438e9c5292ce5fa9119affd2790e9c0050a",
        )
        for row in provenance["files"]:
            self.assertEqual(
                hashlib.sha256((root / row["file"]).read_bytes()).hexdigest(),
                row["sha256"],
                row["file"],
            )

    def test_restricted_embedding_is_rejected(self):
        self.assertFalse(_embedding_allowed({"OS/2": NS(fsType=0x0002)}))
        self.assertFalse(_embedding_allowed({"OS/2": NS(fsType=0x0100)}))
        self.assertFalse(_embedding_allowed({"OS/2": NS(fsType=0x0200)}))
        self.assertTrue(_embedding_allowed({"OS/2": NS(fsType=0x0004)}))
        self.assertTrue(_embedding_allowed({"OS/2": NS(fsType=0x0008)}))


if __name__ == "__main__":
    unittest.main()
