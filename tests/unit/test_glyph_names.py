import pymupdf as fitz
import pytest

from paper_auto.ocr import text_layer


def test_real_glyph_order_overrides_sorted_charset() -> None:
    with fitz.open() as pdf:
        page = pdf.new_page()
        xref = page.insert_font(fontname="sample", fontbuffer=fitz.Font("helv").buffer)
        descriptor = pdf.get_new_xref()
        pdf.update_object(descriptor, "<< /CharSet (/wrong) >>")
        pdf.xref_set_key(xref, "FontDescriptor", f"{descriptor} 0 R")
        font = fitz.Font(fontbuffer=pdf.extract_font(xref)[3])
        gid = font.has_glyph(ord("A"))
        assert text_layer._embedded_glyph_name(font, gid, {gid: "wrong"}) == "A"
        assert text_layer._embedded_glyph_name(None, gid, {gid: "A"}) == "A"
        with pytest.raises(ValueError):
            text_layer._embedded_glyph_name(font, 0, {0: "wrong"})


def test_indirect_basefont_name() -> None:
    with fitz.open() as pdf:
        page = pdf.new_page()
        xref = page.insert_font(fontname="helv")
        ref = pdf.get_new_xref()
        pdf.update_object(ref, "/ABCDEF+CMEX10")
        pdf.xref_set_key(xref, "BaseFont", f"{ref} 0 R")
        assert text_layer._font_base_name(pdf, xref) == "CMEX10"
