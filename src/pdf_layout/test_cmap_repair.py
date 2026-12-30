import unittest

import pymupdf as fitz
from cmap_repair import format_cmap, parse_cmap, repair_font


class CMapRepairTests(unittest.TestCase):
    def test_outline_less_space_and_compatibility_characters_survive(self):
        data = b"""1 begincodespacerange <0000> <FFFF> endcodespacerange
3 beginbfchar <0001> <00A0> <0002> <F900> <0003> <D840DC00> endbfchar
endcmap"""
        cmap = parse_cmap(data)
        self.assertEqual(cmap[1], 0x20)
        self.assertEqual(cmap[2], 0x8C48)
        self.assertEqual(cmap[3], 0x20000)
        emitted = format_cmap(cmap, cmap.keys())
        self.assertIn(b"<0001><0020>", emitted.encode())
        self.assertIn(b"<0003><d840dc00>", emitted.encode().lower())
        self.assertEqual(parse_cmap(emitted.encode()), cmap)

    def test_bfrange_array_destinations_and_sequences(self):
        data = b"""2 beginbfrange
<0010> <0011> [<0041> <4E2D>]
<0020> <0022> <0061>
endbfrange"""
        cmap = parse_cmap(data)
        self.assertEqual(
            cmap, {0x10: 0x41, 0x11: 0x4E2D, 0x20: 0x61, 0x21: 0x62, 0x22: 0x63}
        )
        self.assertEqual(parse_cmap(format_cmap(cmap, cmap.keys()).encode()), cmap)

    def test_multi_scalar_bfchar_destinations_survive(self):
        data = b"""4 beginbfchar
<001B> <00660066006C>
<001C> <006600660069>
<001D> <00660066>
<001E> <0064000A>
endbfchar"""
        cmap = parse_cmap(data)
        self.assertEqual(cmap, {
            0x1B: (0x66, 0x66, 0x6C),
            0x1C: (0x66, 0x66, 0x69),
            0x1D: (0x66, 0x66),
            0x1E: (0x64, 0x0A),
        })
        emitted = format_cmap(cmap, cmap.keys())
        self.assertIn("<001b><00660066006c>", emitted)
        self.assertIn("<001e><0064000a>", emitted)
        self.assertEqual(parse_cmap(emitted.encode()), cmap)

    def test_multi_scalar_bfrange_destinations_survive(self):
        data = b"""2 beginbfrange
<0010> <0011> [<00660066> <00410042>]
<0020> <0021> <00660066>
endbfrange"""
        cmap = parse_cmap(data)
        self.assertEqual(cmap, {
            0x10: (0x66, 0x66), 0x11: (0x41, 0x42),
            0x20: (0x66, 0x66), 0x21: (0x66, 0x67),
        })
        self.assertEqual(parse_cmap(format_cmap(cmap, cmap.keys()).encode()), cmap)

    def test_unpaired_surrogate_in_sequence_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unicode scalar"):
            parse_cmap(b"1 beginbfchar <0001> <0066D800> endbfchar")

    def test_invalid_unicode_scalars_are_rejected(self):
        for token in (b"D800", b"DC00", b"110000"):
            with (
                self.subTest(token=token),
                self.assertRaises(ValueError),
            ):
                parse_cmap(b"1 beginbfchar <0001> <" + token + b"> endbfchar")

    def test_oversized_bfrange_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "expansion limit"):
            parse_cmap(b"1 beginbfrange <0000> <10000> <0020> endbfrange")

    def test_unicode_scalar_overflow_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unicode scalar"):
            parse_cmap(b"1 beginbfrange <0001> <FFFF> <0061> endbfrange")
        with self.assertRaisesRegex(ValueError, "Unicode scalar"):
            format_cmap({1: 0x110000}, [1])

    def test_invalid_bfrange_array_length_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "count mismatch"):
            parse_cmap(b"1 beginbfrange <0010> <0011> [<0041>] endbfrange")

    def test_repair_updates_existing_pdf_font_map(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_font(
            fontname="TestFont",
            fontfile="src/pdf_layout/assets/DejaVuSansMono-Regular.ttf",
        )
        page.insert_text((30, 50), "A", fontname="TestFont")
        xref = page.get_fonts(full=True)[0][0]
        cmap = b"""1 begincodespacerange <0000> <FFFF> endcodespacerange
2 beginbfchar <0001> <00A0> <0002> <0041> endbfchar endcmap"""
        stream = doc.get_new_xref()
        doc.update_object(stream, "<<>>")
        doc.update_stream(stream, cmap)
        doc.xref_set_key(xref, "ToUnicode", f"{stream} 0 R")
        self.assertTrue(repair_font(doc, xref))
        updated = doc.xref_stream(stream)
        self.assertIn(b"<0001><0020>", updated)
        self.assertNotIn(b"<0001><00A0>", updated)

    def test_surrogate_pairs_are_not_double_encoded(self):
        cmap = {1: 0x20000}
        emitted = format_cmap(cmap, cmap.keys()).encode()
        self.assertIn(b"<0001><d840dc00>", emitted.lower())
        self.assertEqual(parse_cmap(emitted), cmap)

    def test_utf16_pair_sequences_and_object_replacements_are_serialized(self):
        emitted = format_cmap({1: (0xD835, 0xDC91), 2: 0xFFFC}, [1, 2])
        self.assertIn("<0001><d835dc91>", emitted.lower())
        self.assertIn("<0002><fffc>", emitted.lower())

    def test_unpaired_surrogates_are_rejected_by_formatter(self):
        for value in ((0xD835,), (0xDC91,), (0xD835, 0x41), (0x41, 0xDC91)):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "Unicode scalar"),
            ):
                format_cmap({1: value}, [1])


if __name__ == "__main__":
    unittest.main()
