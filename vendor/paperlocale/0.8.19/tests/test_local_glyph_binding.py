import tempfile
import unittest
from io import BytesIO

import pymupdf as fitz
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.t2CharStringPen import T2CharStringPen
from paperlocale.font_geometry import _source_anchor_glyphs


class LocalGlyphBindingTests(unittest.TestCase):
    def fixture(self, document, glyph, codepoint, width):
        builder = FontBuilder(1000, isTTF=False)
        builder.setupGlyphOrder(['.notdef', glyph])
        builder.setupCharacterMap({codepoint: glyph})
        strings = {}
        for name in ('.notdef', glyph):
            pen = T2CharStringPen(500, None)
            if name != '.notdef':
                pen.moveTo((0, 0))
                pen.lineTo((width, 0))
                pen.lineTo((width, 700))
                pen.lineTo((0, 700))
                pen.closePath()
            strings[name] = pen.getCharString()
        builder.setupCFF('ABCDEF+FixtureLocalGlyph', {
            'FullName': 'FixtureLocalGlyph', 'FamilyName': 'FixtureLocalGlyph',
            'Weight': 'Regular'}, strings, {})
        builder.setupHorizontalMetrics({'.notdef': (500, 0), glyph: (width, 0)})
        output = BytesIO()
        builder.font['CFF '].cff.compile(output, builder.font)
        def obj(value, stream=None):
            ref = document.get_new_xref()
            document.update_object(ref, value)
            if stream is not None:
                document.update_stream(ref, stream)
            return ref
        program = obj('<< /Subtype /Type1C >>', output.getvalue())
        descriptor = obj('<< /Type /FontDescriptor /FontName /FixtureLocalGlyph '
                         '/Flags 4 /FontBBox [0 0 500 700] /ItalicAngle 0 /Ascent 700 '
                         f'/Descent 0 /CapHeight 700 /StemV 80 /FontFile3 {program} 0 R >>')
        font = obj('<< /Type /Font /Subtype /Type1 /BaseFont /FixtureLocalGlyph '
                   f'/FirstChar {codepoint} /LastChar {codepoint} /Widths [{width}] '
                   f'/Encoding /WinAnsiEncoding /FontDescriptor {descriptor} 0 R >>')
        return obj, font

    def page(self, document, font, content):
        page = document.new_page()
        document.xref_set_key(page.xref, 'Resources', f'<< /Font << /F {font} 0 R >> >>')
        stream = document.get_new_xref()
        document.update_object(stream, '<<>>')
        document.update_stream(stream, content)
        document.xref_set_key(page.xref, 'Contents', f'{stream} 0 R')
        return document.reload_page(page)

    def chars(self, page):
        return [{'text': c['c'], 'origin': c['origin'], 'rect': c['bbox'], 'size': s['size']}
                for b in page.get_text('rawdict')['blocks'] for line in b.get('lines', [])
                for s in line['spans'] for c in s['chars']]

    def test_zero_width_continuation_merges_only_with_unique_leader(self):
        with tempfile.TemporaryDirectory(), fitz.open() as document:
            obj, font = self.fixture(document, 'f', ord('f'), 500)
            # One outline maps to both f and i; c has its own origin/glyph.
            cmap = obj('<<>>', b'begincmap 1 begincodespacerange <00> <ff> endcodespacerange '
                              b'1 beginbfchar <66> <00660069> endbfchar endcmap')
            document.update_object(font, document.xref_object(font).replace(
                '/FontDescriptor', f'/ToUnicode {cmap} 0 R /FontDescriptor'))
            page = self.page(document, font, b'BT /F 10 Tf 1 0 0 1 100 700 Tm <66> Tj ET')
            chars = self.chars(page)
            self.assertEqual([c['text'] for c in chars], ['f', 'i'])
            self.assertLess(abs(chars[1]['rect'][2]-chars[1]['rect'][0]), .001)
            glyphs = _source_anchor_glyphs(page, chars, {})
            self.assertEqual(len(glyphs), 1)
            self.assertEqual((glyphs[0]['text'], glyphs[0]['glyph_id']), ('fi', 1))
            self.assertIsNone(_source_anchor_glyphs(page, chars[1:], {}))
            nonzero = {**chars[1], 'rect': (chars[1]['rect'][0], chars[1]['rect'][1],
                                           chars[1]['rect'][0]+2.7696075439453125,
                                           chars[1]['rect'][3])}
            glyphs = _source_anchor_glyphs(page, [chars[0], nonzero], {})
            self.assertEqual(len(glyphs), 1)
            self.assertEqual(glyphs[0]['text'], 'fi')
            self.assertIsNone(_source_anchor_glyphs(page, [nonzero], {}))
            # Duplicate raw continuation evidence is ambiguous, not merged.
            self.assertIsNone(_source_anchor_glyphs(page, [chars[0], nonzero, dict(nonzero)], {}))

    def test_shifted_zero_width_combining_mark_keeps_real_glyph(self):
        with tempfile.TemporaryDirectory(), fitz.open() as document:
            obj, font = self.fixture(document, 'slash', 0x338, 0)
            cmap = obj('<<>>', b'begincmap 1 begincodespacerange <00> <ff> endcodespacerange '
                              b'1 beginbfchar <38> <0338> endbfchar endcmap')
            document.update_object(font, document.xref_object(font).replace(
                '/FontDescriptor', f'/ToUnicode {cmap} 0 R /FontDescriptor'))
            page = self.page(document, font, b'BT /F 10 Tf 1 0 0 1 315.74698 700 Tm <38> Tj ET')
            # Trace fallback for zero-width fonts may use a default advance;
            # explicitly model the observed zero-advance CMSY record.
            page = self.page(document, font, b'BT /F 10 Tf 0 Tc 1 0 0 1 315.74698 700 Tm <38> Tj ET')
            trace = page.get_texttrace()[0]['chars'][0]
            baseline = trace[2][1]
            char = {'text': '\u0338', 'size': 10,
                    'origin': (311.965576171875, baseline),
                    'rect': (311.965576171875, baseline-10,
                             311.965576171875, baseline+10)}
            # The synthetic CFF's missing-width fallback has nonzero advance;
            # model the observed zero-advance CMSY record explicitly.
            from unittest.mock import patch
            traces = page.get_texttrace()
            traces[0]['chars'] = [(0x338, 1, (315.7469787597656, baseline),
                                    (315.7469787597656, baseline-10,
                                     315.7469787597656, baseline+10))]
            with patch.object(page, 'get_texttrace', return_value=traces):
                glyphs = _source_anchor_glyphs(page, [char], {})
                self.assertIsNone(_source_anchor_glyphs(page, [{
                    **char, 'rect': (char['rect'][0], char['rect'][1],
                                    char['rect'][0]+20, char['rect'][3])}], {}))
            self.assertEqual(len(glyphs), 1)
            self.assertEqual(glyphs[0]['text'], '\u0338')
            self.assertEqual(glyphs[0]['glyph_id'], 1)
            self.assertEqual(glyphs[0]['origin'], trace[2])
            self.assertFalse(glyphs[0]['empty'])
            without_size = {key: value for key, value in char.items() if key != 'size'}
            with patch.object(page, 'get_texttrace', return_value=traces):
                self.assertEqual(len(_source_anchor_glyphs(page, [without_size], {})), 1)
            self.assertIsNone(_source_anchor_glyphs(
                page, [{**char, 'rect': (char['rect'][0], char['rect'][1],
                                        char['rect'][0]+20, char['rect'][3])}], {}))
