
import hashlib
from types import SimpleNamespace

import fitz
import pytest

from paper_auto.ocr.classifier import classify_pages
from paper_auto.ocr.gateway import OCRError, OCRGateway
from paper_auto.ocr.text_layer import (
    add_math_text,
    build_prepared_pdf,
    repair_type1_cmaps,
)


def pdf(path, pages):
    document = fitz.open()
    for text in pages:
        page = document.new_page(width=300, height=400)
        if text:
            page.insert_text((30, 50), text, fontname="china-s")
    document.save(path)
    document.close()


def test_digital_zero_ocr(tmp_path):
    source = tmp_path / "digital.pdf"
    pdf(source, ["A sufficiently long native text page with printable content."])
    gateway = OCRGateway("http://127.0.0.1:1", "fixture")
    prepared, receipt = build_prepared_pdf(source, tmp_path / "work", gateway)
    assert receipt["provider_job_ids"] == []
    assert receipt["evidence"] == "not_requested"
    assert prepared.read_bytes() == source.read_bytes()


def test_fallback_classification(tmp_path):
    source = tmp_path / "mixed.pdf"
    pdf(source, ["A sufficiently long native text page with printable content.", "tiny",
                  "This broken page has enough printable text to otherwise be native."])
    classes = classify_pages(source)
    assert [row.kind for row in classes] == ["native", "ocr", "native"]


def test_ocr_client_fallback_and_evidence(tmp_path):
    class Client:
        def __init__(self):
            self.calls = []
        def post(self, url, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                return Response(422, {"error": {"code": "provider_model_rejected"}})
            return Response(202, {"job_id": "job-2", "model": "PaddleOCR-VL-1.6"})
        def get(self, url, **kwargs):
            if url.endswith("/result"):
                return Response(200, {"model": "PaddleOCR-VL-1.6",
                                      "provider_model_evidence": {"model": "PaddleOCR-VL-1.6"},
                                      "pages": []})
            return Response(200, {"job_id": "job-2", "status": "succeeded",
                                  "model": "PaddleOCR-VL-1.6"})
    source = tmp_path / "scan.pdf"
    pdf(source, [""])
    client = Client()
    gateway = OCRGateway("http://gateway", "token", client=client, poll_seconds=0)
    job, evidence = gateway.run(source, [1], intent_dir=tmp_path / "intent")
    assert job.requested_model == "PaddleOCR-VL-1.6"
    assert evidence["actual_model"] == "PaddleOCR-VL-1.6"
    assert evidence["evidence"] == "observed"
    assert client.calls[1]["params"]["layout_model"] == "PaddleOCR-VL-1.6"
    assert client.calls[0]["headers"]["Idempotency-Key"] != client.calls[1]["headers"]["Idempotency-Key"]


def test_submit_declares_pdf_media_type(tmp_path):
    class Client:
        def __init__(self):
            self.headers = None
        def post(self, url, **kwargs):
            self.headers = kwargs["headers"]
            return Response(202, {"job_id": "job-pdf"})
    source = tmp_path / "scan.pdf"
    pdf(source, [""])
    client = Client()
    gateway = OCRGateway("http://gateway", "token", client=client)
    job = gateway.submit(source, pages=[1])
    assert job.job_id == "job-pdf"
    assert client.headers["Content-Type"] == "application/pdf"
    assert len(client.headers["X-Content-SHA256"]) == 64


def test_prepared_pdf_uses_layout_blocks_and_scales_raster_boxes(tmp_path):
    class Client:
        def post(self, *args, **kwargs):
            assert kwargs["headers"]["Content-Type"] == "application/pdf"
            return Response(202, {"job_id": "layout-job"})
        def get(self, url, **kwargs):
            if url.endswith("/result"):
                page = {
                    "number": 1, "width": 600, "height": 800, "markdown": "recognized",
                    "structured": {
                        "width": 600, "height": 800,
                        "parsing_res_list": [{
                            "block_label": "text", "block_content": "recognized",
                            "block_bbox": [60, 60, 540, 140],
                        }],
                    },
                }
                return Response(200, {"job_id": "layout-job", "source": {"sha256": hashlib.sha256(source.read_bytes()).hexdigest()}, "pages": [page]})
            return Response(200, {"job_id": "layout-job", "status": "succeeded",
                                  "model": "PaddleOCR-VL-1.8"})
    source = tmp_path / "layout-scan.pdf"
    pdf(source, [""])
    gateway = OCRGateway("http://gateway", "token", client=Client(), poll_seconds=0)
    prepared, receipt = build_prepared_pdf(source, tmp_path / "layout-work", gateway)
    assert receipt["recognized_characters"] == 10
    assert receipt["evidence"] == "requested_only"
    with fitz.open(prepared) as document:
        assert document[0].get_text().strip() == "recognized"
        assert all(trace["type"] == 3 for trace in document[0].get_texttrace())


def test_prepared_pdf_preserves_native_and_ocr_page_links(tmp_path):
    source = tmp_path / 'mixed-link.pdf'
    with fitz.open() as document:
        native = document.new_page(width=300, height=400)
        native.insert_text((30, 50), 'A sufficiently long native page with a searchable reference.')
        native.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(30, 35, 220, 60),
                            'uri': 'https://example.org/native'})
        document.new_page(width=300, height=400)
        document.save(source)
    result = {
        'source': {'sha256': hashlib.sha256(source.read_bytes()).hexdigest()},
        'pages': [{'number': 2, 'width': 300, 'height': 400, 'structured': {
            'width': 300, 'height': 400, 'parsing_res_list': [{
                'block_label': 'text', 'block_content': 'recovered reference',
                'block_bbox': [30, 60, 270, 120],
            }],
        }}],
    }
    gateway = OCRGateway('http://gateway', 'fixture')
    gateway.run = lambda *_args, **_kwargs: (
        SimpleNamespace(job_id='mixed-links', result=result),
        {'actual_model': None, 'provider_model_evidence': None,
         'evidence': 'requested_only', 'fallback_reason': None},
    )
    prepared, _receipt = build_prepared_pdf(source, tmp_path / 'mixed-link-work', gateway)
    with fitz.open(prepared) as output:
        assert any(link.get('uri') == 'https://example.org/native'
                   for link in output[0].get_links())
        assert 'recoveredreference' in ''.join(output[1].get_text().split())


def test_add_math_text_preserves_native_text_and_pixels():
    document = fitz.open()
    page = document.new_page(width=300, height=400)
    page.insert_text((30, 50), "Native source text stays intact.", fontname="helv")
    before_text = page.get_text()
    before_pixels = page.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False).samples
    expression = "The energy is $E=mc^2$ and momentum is $p=mv$."

    assert add_math_text(page, fitz.Rect(30, 100, 270, 180), expression) == len(expression)

    assert page.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False).samples == before_pixels
    assert page.get_text().startswith(before_text)
    assert "".join(page.get_text().split()).endswith(
        "".join(expression.split())
    )
    assert all(span["type"] == 3 for span in page.get_texttrace()[1:])
    document.close()


def test_add_math_text_rejects_invalid_unicode_cmap():
    document = fitz.open()
    page = document.new_page(width=300, height=400)
    before = page.get_contents()

    with pytest.raises(ValueError, match="invalid Unicode mapping"):
        add_math_text(page, fitz.Rect(30, 30, 270, 100), "bad \ufffd mapping")
    with pytest.raises(ValueError, match="not representable"):
        add_math_text(page, fitz.Rect(30, 30, 270, 100), "unavailable \ue000 glyph")

    assert page.get_contents() == before
    document.close()


def test_prepared_math_pdf_preserves_native_pages_and_sha(tmp_path):
    class Client:
        def post(self, *args, **kwargs):
            return Response(202, {"job_id": "math-job"})

        def get(self, url, **kwargs):
            if url.endswith("/result"):
                return Response(200, {
                    "job_id": "math-job",
                    "source": {"sha256": hashlib.sha256(source.read_bytes()).hexdigest()}, "pages": [{
                        "number": 2, "width": 300, "height": 400,
                        "structured": {
                            "width": 300, "height": 400,
                            "parsing_res_list": [{
                                "block_label": "text",
                                "block_content": "The energy is $E=mc^2$.",
                                "block_bbox": [30, 60, 270, 140],
                            }],
                        },
                    }],
                })
            return Response(200, {"job_id": "math-job", "status": "succeeded",
                                  "model": "PaddleOCR-VL-1.8"})

    source = tmp_path / "math-source.pdf"
    pdf(source, [
        "This native page has enough printable text to remain unchanged.",
        "",
    ])
    gateway = OCRGateway("http://gateway", "token", client=Client(), poll_seconds=0)
    prepared, receipt = build_prepared_pdf(source, tmp_path / "math-work", gateway)

    assert receipt["recognized_characters"] == len("The energy is $E=mc^2$.")
    assert receipt["prepared_sha256"] == hashlib.sha256(prepared.read_bytes()).hexdigest()
    with fitz.open(source) as original, fitz.open(prepared) as document:
        assert len(document) == len(original) == 2
        assert document[0].get_text() == original[0].get_text()
        assert "".join(document[1].get_text().split()) == "Theenergyis$E=mc^2$."
        assert all(span["type"] == 3 for span in document[1].get_texttrace())


def test_prepared_pdf_repairs_native_type1_nul_cmap(tmp_path):
    source = tmp_path / "native-type1.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=400)
    page.insert_text((30, 50), "A sufficiently long native source page for OCR classification.",
                     fontname="helv")
    font_xref = page.get_fonts()[0][0]
    document.xref_set_key(font_xref, "Encoding",
                          "<< /Type /Encoding /BaseEncoding /WinAnsiEncoding /Differences [65 /Delta] >>")
    document.xref_set_key(font_xref, "BaseEncoding", "/WinAnsiEncoding")
    document.xref_set_key(font_xref, "Differences", "[65 /Delta]")
    document.update_stream(page.get_contents()[0], b"q BT /helv 11 Tf 1 0 0 1 30 350 Tm [<00>] TJ ET Q")
    document.new_page(width=300, height=400)
    shared_page = document.new_page(width=300, height=400)
    shared_page.insert_text((30, 50), "A sufficiently long native source page sharing the repaired font.",
                            fontname="helv")
    assert shared_page.get_fonts()[0][0] == font_xref
    document.save(source)
    document.close()
    source_bytes = source.read_bytes()
    with fitz.open(source) as original:
        assert "\x00" in original[0].get_text()
        pixels = [page.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False).samples
                  for page in original]
        page3_text = original[2].get_text()

    class Client:
        def post(self, *args, **kwargs):
            return Response(202, {"job_id": "native-repair-job"})

        def get(self, url, **kwargs):
            if url.endswith("/result"):
                return Response(200, {
                    "job_id": "native-repair-job",
                    "source": {"sha256": hashlib.sha256(source.read_bytes()).hexdigest()}, "pages": [{
                        "number": 1, "width": 300, "height": 400,
                        "structured": {
                            "width": 300, "height": 400,
                            "parsing_res_list": [{
                                "block_label": "text", "block_content": "reviewed source",
                                "block_bbox": [30, 200, 270, 280],
                            }],
                        },
                    }, {
                        "number": 2, "width": 300, "height": 400,
                        "structured": {
                            "width": 300, "height": 400,
                            "parsing_res_list": [{
                                "block_label": "text", "block_content": "reviewed blank page",
                                "block_bbox": [30, 200, 270, 280],
                            }],
                        },
                    }],
                })
            return Response(200, {"job_id": "native-repair-job", "status": "succeeded",
                                  "model": "PaddleOCR-VL-1.6"})

    gateway = OCRGateway("http://gateway", "token", client=Client(), poll_seconds=0)
    prepared, receipt = build_prepared_pdf(source, tmp_path / "repair-work", gateway)
    assert source.read_bytes() == source_bytes
    assert receipt["cmap_repairs"][0]["repaired_codes"]["0"] == "Delta"
    assert receipt["cmap_repairs"][0]["mapping"]["0"] == 0x2206
    assert receipt["cmap_repairs"][0]["pages"] == [1, 3]
    assert receipt["prepared_sha256"] == hashlib.sha256(prepared.read_bytes()).hexdigest()
    with fitz.open(prepared) as document:
        text = document[0].get_text()
        assert "\x00" not in text
        assert text.startswith("∆\n")
        assert document[2].get_text() == page3_text
        for number in (0, 2):
            assert document[number].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False).samples == pixels[number]


def test_prepared_pdf_repairs_type1_charset_glyph_ids(tmp_path):
    source = tmp_path / "type1-charset.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=400)
    page.insert_text((30, 50), "A sufficiently long native source page.", fontname="helv")
    font_xref = page.get_fonts()[0][0]
    descriptor = document.get_new_xref()
    document.update_object(descriptor, "<< /Type /FontDescriptor /CharSet (/parenleftbig) >>")
    document.xref_set_key(font_xref, "FontDescriptor", f"{descriptor} 0 R")
    encoding = document.get_new_xref()
    document.update_object(encoding, "<< /Type /Encoding /Differences [1 /parenleftbig] >>")
    document.xref_set_key(font_xref, "Encoding", f"{encoding} 0 R")
    document.update_stream(page.get_contents()[0],
                           b"q BT /helv 11 Tf 1 0 0 1 30 350 Tm [<01>] TJ ET Q")
    document.save(source)
    document.close()
    with fitz.open(source) as original:
        assert "\ufffd" in [chr(char[0]) for span in original[0].get_texttrace()
                            for char in span["chars"]]
        pixels = original[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False).samples

    class Client:
        def post(self, *args, **kwargs):
            return Response(202, {"job_id": "charset-job"})

        def get(self, url, **kwargs):
            if url.endswith("/result"):
                return Response(200, {
                    "job_id": "charset-job",
                    "source": {"sha256": hashlib.sha256(source.read_bytes()).hexdigest()}, "pages": [{
                        "number": 1, "width": 300, "height": 400,
                        "structured": {
                            "width": 300, "height": 400,
                            "parsing_res_list": [{
                                "block_label": "text", "block_content": "reviewed",
                                "block_bbox": [30, 200, 270, 280],
                            }],
                        },
                    }],
                })
            return Response(200, {"job_id": "charset-job", "status": "succeeded",
                                  "model": "PaddleOCR-VL-1.6"})

    gateway = OCRGateway("http://gateway", "token", client=Client(), poll_seconds=0)
    prepared, receipt = build_prepared_pdf(source, tmp_path / "charset-work", gateway)
    assert receipt["cmap_repairs"][0]["repaired_codes"] == {"1": "parenleftbig"}
    assert receipt["cmap_repairs"][0]["mapping"]["1"] == ord("(")
    with fitz.open(prepared) as document:
        text = document[0].get_text()
        assert "\x00" not in text and "\ufffd" not in text
        assert text.startswith("(\n")
        assert document[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False).samples == pixels


def _stub_ocr_result(tmp_path, pages, *, source_sha=None):
    source = tmp_path / "scan.pdf"
    pdf(source, [""])
    result = {
        "job_id": "stub-job",
        "source": {"sha256": source_sha or hashlib.sha256(source.read_bytes()).hexdigest()},
        "pages": pages,
    }
    gateway = OCRGateway("http://gateway", "token")
    gateway.run = lambda *_args, **_kwargs: (
        SimpleNamespace(job_id="stub-job", result=result),
        {"actual_model": None, "provider_model_evidence": None,
         "evidence": "requested_only", "fallback_reason": None},
    )
    return source, gateway


def _ocr_page(number=1, blocks=(), width=300, height=400):
    return {"number": number, "width": width, "height": height,
            "structured": {"width": width, "height": height,
                           "parsing_res_list": list(blocks)}}


def test_protected_only_ocr_page_is_valid_without_inventing_text(tmp_path):
    source, gateway = _stub_ocr_result(tmp_path, [_ocr_page(blocks=[
        {"block_label": "image", "block_content": "", "block_bbox": [20, 20, 280, 380]},
        {"block_label": "number", "block_content": "1", "block_bbox": [140, 370, 160, 390]},
    ])])
    prepared, receipt = build_prepared_pdf(source, tmp_path / "protected-work", gateway)
    assert receipt["recognized_characters"] == 0
    with fitz.open(source) as original, fitz.open(prepared) as output:
        assert output[0].get_pixmap().samples == original[0].get_pixmap().samples
        assert output[0].get_text().strip() == ""


def test_truly_empty_ocr_result_still_fails(tmp_path):
    source, gateway = _stub_ocr_result(tmp_path, [_ocr_page()])
    with pytest.raises(ValueError, match="OCR produced no usable characters"):
        build_prepared_pdf(source, tmp_path / "empty-work", gateway)
    assert not (tmp_path / "empty-work" / "prepared.pdf").exists()


def test_ocr_result_from_another_source_is_rejected_before_mutation(tmp_path):
    source, gateway = _stub_ocr_result(
        tmp_path, [_ocr_page(blocks=[
            {"block_label": "text", "block_content": "foreign text",
             "block_bbox": [20, 20, 280, 100]},
        ])], source_sha="0" * 64,
    )
    with pytest.raises(OCRError, match="different source PDF") as failure:
        build_prepared_pdf(source, tmp_path / "foreign-work", gateway)
    assert failure.value.code == "ocr_result_source_mismatch"
    assert not (tmp_path / "foreign-work" / "prepared.pdf").exists()


def test_markdown_fallback_survives_raster_normalization(tmp_path):
    source, gateway = _stub_ocr_result(tmp_path, [{
        "number": 1, "width": 600, "height": 800,
        "markdown": "# Recovered line\nSecond recovered line",
    }])
    prepared, _receipt = build_prepared_pdf(source, tmp_path / "markdown-work", gateway)
    with fitz.open(prepared) as document:
        assert "Recoveredline" in "".join(document[0].get_text().split())
        assert "Secondrecoveredline" in "".join(document[0].get_text().split())


def _cid_font_bytes(*, ambiguous=False):
    from io import BytesIO

    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    builder = FontBuilder(1000, isTTF=True)
    order = ['.notdef', 'space', 'A', 'B']
    builder.setupGlyphOrder(order)
    character_map = {32: 'space', 65: 'A'}
    if ambiguous:
        character_map = {32: 'space', 65: 'B', 66: 'B'}
    builder.setupCharacterMap(character_map)
    glyphs = {}
    for name in order:
        pen = TTGlyphPen(None)
        if name != '.notdef':
            pen.moveTo((100, 0))
            pen.lineTo((500, 700))
            pen.lineTo((900, 0))
            pen.closePath()
        glyphs[name] = pen.glyph()
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics({name: (1000, 0) for name in order})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({'familyName': 'Fixture', 'styleName': 'Regular',
                            'uniqueFontIdentifier': 'Fixture', 'fullName': 'Fixture',
                            'psName': 'Fixture'})
    builder.setupOS2(sTypoAscender=800, sTypoDescender=-200,
                     usWinAscent=800, usWinDescent=200)
    builder.setupPost()
    builder.setupMaxp()
    output = BytesIO()
    builder.save(output)
    return output.getvalue()


class _CIDDocument:
    def __init__(self, *, ambiguous=False):
        self.font_data = _cid_font_bytes(ambiguous=ambiguous)
        self.ambiguous = ambiguous
        self.streams = {}
        self.objects = {}
        self.trace = [{'type': 0, 'opacity': 1, 'font': 'Fixture',
                       'chars': [(0xFFFD, 2, (30, 50), (30, 40, 40, 60))]}]
        self.pages = [SimpleNamespace(
            number=0,
            rect=fitz.Rect(0, 0, 300, 400),
            rotation=0,
            get_fonts=lambda full=True: [(1, 'ttf', 'Type0', 'Fixture', 'F1', '', 0)],
            get_texttrace=lambda: self.trace,
        )]
        self.codes = (65, 66) if ambiguous else (65,)
        self.cmap = (b'/CIDInit /ProcSet findresource begin 12 dict begin begincmap '
                     b'/CMapName /Fixture def /CMapType 2 def '
                     b'1 begincodespacerange <0000> <FFFF> endcodespacerange '
                     + str(len(self.codes)).encode() + b' beginbfchar '
                     + b''.join(f'<{code:04X}> <D835>'.encode() for code in self.codes)
                     + b' endbfchar endcmap end end')
        self.streams[3] = self.cmap
        self.streams[4] = b'\x00\x00' * 65 + b''.join(
            ((3 if ambiguous else 2).to_bytes(2, 'big')) for _code in self.codes)

    def __iter__(self):
        return iter(self.pages)

    def __getitem__(self, index):
        return self.pages[index]

    def xref_get_key(self, xref, key):
        values = {
            (1, 'Subtype'): ('name', '/Type0'),
            (1, 'BaseFont'): ('name', '/Fixture'),
            (1, 'ToUnicode'): ('xref', '3 0 R'),
            (1, 'DescendantFonts'): ('array', '[2 0 R]'),
            (2, 'CIDToGIDMap'): ('xref', '4 0 R'),
        }
        return values.get((xref, key), ('null', 'null'))

    def extract_font(self, xref):
        return 'Fixture', 'ttf', 'Type0', self.font_data

    def xref_stream(self, xref):
        return self.streams[xref]

    def update_stream(self, xref, data):
        self.streams[xref] = data


def test_unmapped_cmap_glyphs_require_ocr_protection_and_preserve_content():
    from paper_auto.ocr.text_layer import (
        _parse_cmap_preserving_invalid,
        replace_unmapped_cmap_glyphs,
    )
    document = _CIDDocument()
    original_stream = document.streams[3]
    ocr_pages = {1: {'width': 300, 'height': 400, 'structured': {
        'width': 300, 'height': 400, 'parsing_res_list': [{
            'block_label': 'formula', 'block_bbox': [0, 0, 100, 100],
            'block_content': '',
        }],
    }}}
    repairs = replace_unmapped_cmap_glyphs(document, [1], ocr_pages)
    assert repairs[0]['mapping'] == {'65': 0xFFFC}
    assert repairs[0]['replacement'] == 'object'
    assert _parse_cmap_preserving_invalid(document.streams[3])[65] == 0xFFFC
    assert document.streams[3] != original_stream
    document = _CIDDocument()
    document.trace = [{'type': 0, 'opacity': 1, 'font': 'Fixture',
                       'chars': [(0xFFFD, 2, (30, 50), (250, 40, 260, 60))]}]
    document.pages = [SimpleNamespace(
        number=0,
        rect=fitz.Rect(0, 0, 300, 400),
        rotation=0,
        get_fonts=lambda full=True: [(1, 'ttf', 'Type0', 'Fixture', 'F1', '', 0)],
        get_texttrace=lambda: document.trace,
    )]
    with pytest.raises(ValueError, match='outside protected regions'):
        replace_unmapped_cmap_glyphs(document, [1], ocr_pages)


@pytest.mark.parametrize('value,invalid', [
    ((0xD835, 0xDC91), False),
    ((0xD835,), True),
    ((0xDC91,), True),
    ((0xD835, 0x0041), True),
    ((0xDC91, 0xD835), True),
    ((0x41,), False),
    ((0,), True),
    ((0xFFFD,), True),
    ((), True),
])
def test_cmap_unicode_validity_respects_utf16(value, invalid):
    from paper_auto.ocr.text_layer import _invalid_cmap_unicode
    assert _invalid_cmap_unicode(value) is invalid


def test_invalid_trace_items_accepts_utf16_pairs():
    from paper_auto.ocr.text_layer import _contains_ordered_text, _invalid_trace_items
    assert _contains_ordered_text('source inserted text preserved', 'sourcetextpreserved')
    assert not _contains_ordered_text('ba', 'ab')
    pair = [(0xD835, 1, (0, 0), (0, 0, 1, 1)),
            (0xDC91, 1, (1, 0), (1, 0, 2, 1))]
    assert _invalid_trace_items({'chars': pair}) == []
    assert _invalid_trace_items({'chars': pair[:1]}) == pair[:1]
    assert _invalid_trace_items({'chars': pair[1:]}) == pair[1:]
    assert _invalid_trace_items({'chars': [(0xFFFD, 1, (0, 0), (0, 0, 1, 1))]})


def test_cid_cmap_repair_requires_unique_embedded_unicode():
    from paper_auto.ocr.text_layer import repair_invalid_cid_cmaps
    document = _CIDDocument()
    repairs = repair_invalid_cid_cmaps(document)
    assert repairs[0]['mapping'] == {'65': 65}
    with fitz.open() as output:
        page = output.new_page()
        page.insert_font(fontname='Fixture', fontbuffer=document.font_data)
        assert '\ufffd' not in page.get_text()


def test_cid_cmap_repair_keeps_ambiguous_glyph_mapping_unchanged():
    from paper_auto.ocr.text_layer import repair_invalid_cid_cmaps
    document = _CIDDocument(ambiguous=True)
    assert repair_invalid_cid_cmaps(document) == []
    assert document.streams[3] == document.cmap


def test_input_rejection_does_not_fallback(tmp_path):
    class Client:
        def __init__(self): self.calls = 0
        def post(self, *args, **kwargs):
            self.calls += 1
            return Response(422, {"error": {"code": "provider_input_rejected"}})
    source = tmp_path / "scan.pdf"
    pdf(source, [""])
    client = Client()
    with pytest.raises(OCRError, match="provider_input_rejected"):
        OCRGateway("http://gateway", "token", client=client).run(source, [1])
    assert client.calls == 1


def test_prepared_pdf_resumes_existing_intent_after_interruption(tmp_path):
    source = tmp_path / "scan.pdf"
    pdf(source, [""])

    class Client:
        def __init__(self):
            self.keys = []
            self.interrupt = True

        def post(self, *args, **kwargs):
            self.keys.append(kwargs["headers"]["Idempotency-Key"])
            return Response(202, {"job_id": "resume-job"})

        def get(self, url, **kwargs):
            if url.endswith("/result"):
                if self.interrupt:
                    self.interrupt = False
                    raise RuntimeError("interrupted after provider submission")
                return Response(200, {
                    "job_id": "resume-job", "model": "PaddleOCR-VL-1.8",
                    "source": {"sha256": hashlib.sha256(source.read_bytes()).hexdigest()}, "pages": [{"number": 1, "width": 300, "height": 400, "structured": {
                        "width": 300, "height": 400, "parsing_res_list": [{
                            "block_label": "text", "block_content": "recovered text",
                            "block_bbox": [30, 50, 270, 120],
                        }],
                    }}],
                })
            return Response(200, {"job_id": "resume-job", "status": "succeeded",
                                  "model": "PaddleOCR-VL-1.8"})

    client = Client()
    gateway = OCRGateway("http://gateway", "token", client=client, poll_seconds=0)
    work = tmp_path / "resume-work"
    with pytest.raises(RuntimeError, match="interrupted after provider submission"):
        build_prepared_pdf(source, work, gateway)
    assert (work / "ocr" / "intent.json").is_file()
    assert not (work / "prepared.pdf").exists()
    prepared, receipt = build_prepared_pdf(source, work, gateway)
    assert prepared.is_file()
    assert receipt["provider_job_ids"] == ["resume-job"]
    assert len(client.keys) == 2 and client.keys[0] == client.keys[1]
    with fitz.open(source) as original, fitz.open(prepared) as output:
        assert original[0].get_pixmap().samples == output[0].get_pixmap().samples


def test_requested_only_evidence(tmp_path):
    class Client:
        def post(self, *args, **kwargs):
            return Response(202, {"job_id": "job-1"})
        def get(self, url, **kwargs):
            if url.endswith("/result"):
                return Response(200, {"model": "PaddleOCR-VL-1.8", "pages": []})
            return Response(200, {"job_id": "job-1", "status": "succeeded", "model": "PaddleOCR-VL-1.8"})
    source = tmp_path / "scan.pdf"
    pdf(source, [""])
    job, evidence = OCRGateway("http://gateway", "token", client=Client()).run(source, [1])
    assert evidence["actual_model"] is None
    assert evidence["evidence"] == "requested_only"


class Response:
    def __init__(self, status_code, body): self.status_code, self.body = status_code, body
    def json(self): return self.body


def _shared_name_type1_document(second_encoding: str) -> tuple[fitz.Document, int, int]:
    """One page carrying two Type1 font objects that share a BaseFont name."""
    document = fitz.open()
    page = document.new_page(width=300, height=400)
    page.insert_text((30, 50), "A sufficiently long native source page.", fontname="helv")
    page.insert_text((30, 80), "A second native source line on the same page.", fontname="tiro")
    first, second = (font[0] for font in page.get_fonts(full=True))
    for xref in (first, second):
        document.xref_set_key(xref, "BaseFont", "/AAAAAA+Shared")
    document.xref_set_key(first, "Encoding",
                          "<< /Type /Encoding /Differences [1 /parenleftbig] >>")
    document.xref_set_key(second, "Encoding", second_encoding)
    document.update_stream(page.get_contents()[0],
                           b"q BT /helv 11 Tf 1 0 0 1 30 350 Tm [<01>] TJ ET Q")
    return document, first, second


def test_type1_same_name_fonts_resolve_to_the_one_that_can_draw_the_span():
    document, first, second = _shared_name_type1_document("<< /Type /Encoding >>")
    try:
        assert repair_type1_cmaps(document) == [{
            "font_xref": first,
            "base_font": "/AAAAAA+Shared",
            "repaired_codes": {"1": "parenleftbig", "0": "parenleftbig"},
            "mapping": {"1": ord("("), "0": ord("(")},
            "pages": [1],
        }]
    finally:
        document.close()


def test_type1_same_name_fonts_still_reject_genuine_ambiguity():
    document, _, _ = _shared_name_type1_document(
        "<< /Type /Encoding /Differences [2 /parenrightbig] >>")
    try:
        with pytest.raises(ValueError, match="Type1 font name Shared is ambiguous"):
            repair_type1_cmaps(document)
    finally:
        document.close()
