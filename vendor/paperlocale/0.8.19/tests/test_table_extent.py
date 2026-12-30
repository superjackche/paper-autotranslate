from types import SimpleNamespace

import pymupdf as fitz
import pytest
from paperlocale.source_layout import _table_extent


def detection(page, rect, *, kind='table', confidence=.95):
    return {'page': page.number + 1, 'kind': kind, 'rect': rect, 'confidence': confidence}


def test_visual_table_replaces_only_unambiguous_detector_margin():
    document = fitz.open()
    page = document.new_page(width=400, height=400)
    page.insert_text((20, 40), 'editable body', fontsize=12)
    page.insert_text((120, 100), 'table text', fontsize=10)
    table = SimpleNamespace(bbox=(100, 30, 300, 200), cells=[
        (110, 30, 290, 70), (110, 70, 290, 110), (110, 110, 290, 190)])
    visual = (110, 70, 290, 190)
    assert _table_extent(page, table, [detection(page, visual)]) == fitz.Rect(visual)


def test_real_table_margin_content_keeps_detector_extent():
    document = fitz.open()
    page = document.new_page(width=400, height=400)
    page.insert_text((110, 55), 'owned heading', fontsize=10)
    page.insert_text((120, 100), 'table text', fontsize=10)
    table = SimpleNamespace(bbox=(100, 30, 300, 200), cells=[
        (100, 30, 300, 70), (120, 70, 300, 100), (100, 100, 300, 200)])
    visual = (110, 70, 290, 190)
    assert _table_extent(page, table, [detection(page, visual)]) == fitz.Rect(100, 30, 300, 200)


def test_absent_or_ambiguous_visual_evidence_keeps_detector_bbox():
    document = fitz.open()
    page = document.new_page(width=400, height=400)
    page.insert_text((120, 100), 'table text', fontsize=10)
    table = SimpleNamespace(bbox=(100, 30, 300, 200), cells=[
        (110, 30, 290, 70), (110, 70, 290, 100), (110, 100, 290, 190)])
    assert _table_extent(page, table, []) == fitz.Rect(100, 30, 300, 200)
    assert _table_extent(page, table, [detection(page, (100, 70, 290, 190))]) == fitz.Rect(100, 30, 300, 200)
    assert _table_extent(page, table, [detection(page, (110, 70, 290, 190), confidence=.79)]) == fitz.Rect(100, 30, 300, 200)
    assert _table_extent(page, table, [{'kind': 'table', 'rect': (110, 70, 290, 190), 'confidence': .95}]) == fitz.Rect(100, 30, 300, 200)
    assert _table_extent(page, table, [{**detection(page, (110, 70, 290, 190)), 'page': 2}]) == fitz.Rect(100, 30, 300, 200)


def test_no_cells_or_no_populated_cell_text_keeps_detector_bbox():
    document = fitz.open()
    page = document.new_page(width=400, height=400)
    table = SimpleNamespace(bbox=(100, 30, 300, 200), cells=[])
    visual = (110, 70, 290, 190)
    assert _table_extent(page, table, [detection(page, visual)]) == fitz.Rect(100, 30, 300, 200)
    table.cells = [(110, 30, 290, 70), (110, 70, 290, 190)]
    assert _table_extent(page, table, [detection(page, visual)]) == fitz.Rect(100, 30, 300, 200)


def test_figure_dominated_native_table_guard_requires_qualified_visual_evidence():
    document = fitz.open()
    page = document.new_page(width=400, height=400)
    page.insert_text((20, 80), 'Body prose above the figure', fontsize=10)
    page.insert_text((20, 115), 'continued body prose', fontsize=10)
    table = SimpleNamespace(bbox=(10, 100, 390, 300), cells=[(10, 100, 390, 120), (20, 120, 380, 290)])
    figure = detection(page, (20, 120, 380, 290), kind='figure')
    plain = detection(page, (10, 60, 390, 130), kind='plain text')
    from paperlocale.source_layout import _native_table_in_figure
    assert _native_table_in_figure(page, table, [figure, plain])
    assert not _native_table_in_figure(page, table, [figure])
    assert not _native_table_in_figure(page, table, [dict(figure, confidence=.79), plain])
    assert not _native_table_in_figure(page, table, [dict(figure, page=2), plain])
    assert not _native_table_in_figure(page, table, [dict(figure, kind='table'), plain])
    assert not _native_table_in_figure(page, table, [detection(page, (20, 120, 380, 180), kind='figure'), plain])
    assert not _native_table_in_figure(page, table, [figure, dict(plain, confidence=.79)])
    assert not _native_table_in_figure(page, table, [figure, dict(plain, rect=(10, 130, 390, 160))])
    assert not _native_table_in_figure(page, table, [])


def test_new_plan_rejects_false_table_but_keeps_visual_figure(tmp_path, monkeypatch):
    from paperlocale.source_layout import extract_layout
    source = tmp_path / 'source.pdf'
    figure_rect = [20, 60, 220, 180]
    with fitz.open() as document:
        page = document.new_page(width=240, height=200)
        page.insert_text((20, 45), 'Body prose before figure', fontsize=10)
        page.draw_rect(fitz.Rect(figure_rect), color=(0, 0, 0), width=.5)
        document.save(source)
    false_table = SimpleNamespace(bbox=(10, 30, 230, 190), cells=[(10, 30, 230, 60), (20, 60, 220, 180)])
    monkeypatch.setattr(fitz.Page, 'find_tables',
                        lambda _page: SimpleNamespace(tables=[false_table]))
    detections = [
        {'page': 1, 'kind': 'figure', 'rect': figure_rect, 'confidence': .95},
        {'page': 1, 'kind': 'plain text', 'rect': [10, 20, 230, 70], 'confidence': .95},
    ]
    guarded = extract_layout(source, detections, paragraph=True, figure_table_guard=True)
    legacy = extract_layout(source, detections, paragraph=True, figure_table_guard=False)
    assert guarded['native_table_prose_guard'] is True
    assert guarded['native_table_extent_guard'] is True
    assert 'figure_table_guard_revision' not in legacy
    assert any(region['kind'] == 'figure' and region['rect'] == figure_rect
               for region in guarded['protected_regions'])
    assert not any(region['kind'] == 'table' and region['rect'] == list(false_table.bbox)
                   for region in guarded['protected_regions'])
    assert any(region['kind'] == 'table' and region['rect'] == list(false_table.bbox)
               for region in legacy['protected_regions'])
    assert any(block['kind'] == 'body' and 'Body prose' in block['text']
               for block in guarded['blocks'])


def test_prose_line_split_into_cells_is_not_protected_as_table():
    document = fitz.open()
    page = document.new_page(width=400, height=200)
    page.insert_text((30, 100), 'A complete body line with require and the words.', fontsize=10)
    table = SimpleNamespace(bbox=(130, 86, 210, 110), cells=[(130, 86, 175, 110), (175, 86, 210, 110)])
    plain = detection(page, (20, 80, 380, 120), kind='plain text')
    from paperlocale.source_layout import _native_table_in_prose
    assert _native_table_in_prose(page, table, [plain])
    assert not _native_table_in_prose(page, table, [plain, detection(page, table.bbox)])
    assert not _native_table_in_prose(page, table, [dict(plain, confidence=.79)])
    document.close()


def test_table_without_crossing_prose_line_remains_protected():
    document = fitz.open()
    page = document.new_page(width=400, height=200)
    page.insert_text((20, 70), 'Body text outside the candidate table.', fontsize=10)
    page.insert_text((120, 100), 'table', fontsize=10)
    table = SimpleNamespace(bbox=(110, 86, 180, 110), cells=[(110, 86, 180, 110)])
    plain = detection(page, (10, 50, 380, 120), kind='plain text')
    from paperlocale.source_layout import _native_table_in_prose
    assert not _native_table_in_prose(page, table, [plain])
    document.close()


def test_new_plan_rejects_prose_table_but_keeps_real_table(tmp_path, monkeypatch):
    from paperlocale.source_layout import extract_layout
    source = tmp_path / 'prose-table.pdf'
    with fitz.open() as document:
        page = document.new_page(width=400, height=200)
        page.insert_text((20, 100), 'A complete body line with require and the words.', fontsize=10)
        document.save(source)
    false_table = SimpleNamespace(bbox=(130, 86, 210, 110),
                                  cells=[(130, 86, 175, 110), (175, 86, 210, 110)])
    monkeypatch.setattr(fitz.Page, 'find_tables',
                        lambda _page: SimpleNamespace(tables=[false_table]))
    detections = [{'page': 1, 'kind': 'plain text',
                   'rect': [10, 80, 390, 120], 'confidence': .95}]
    plan = extract_layout(source, detections, paragraph=True)
    assert plan['native_table_prose_guard'] is True
    assert plan['native_table_extent_guard'] is True
    assert not any(region['kind'] == 'table' for region in plan['protected_regions'])
    assert any(block['kind'] == 'body' and 'require' in block['text'] for block in plan['blocks'])
    real = extract_layout(source, detections + [
        {'page': 1, 'kind': 'table', 'rect': list(false_table.bbox), 'confidence': .95},
    ], paragraph=True)
    assert any(region['kind'] == 'table' for region in real['protected_regions'])


def test_invisible_ocr_text_under_image_does_not_trigger_native_body_warning(tmp_path):
    from paperlocale.source_layout import extract_layout
    source = tmp_path / 'ocr-under-image.pdf'
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100), False)
    pixmap.clear_with(200)
    with fitz.open() as document:
        page = document.new_page(width=300, height=400)
        page.insert_image(fitz.Rect(20, 80, 280, 380), pixmap=pixmap)
        page.insert_text((30, 100), 'A sufficiently long body sentence for native classification.',
                         fontname='helv', render_mode=3)
        document.save(source)
    detections = [{'page': 1, 'kind': 'plain text',
                   'rect': [20, 80, 280, 380], 'confidence': .95}]
    plan = extract_layout(source, detections, paragraph=True)
    assert not any('图片外框覆盖' in issue for issue in plan['issues'])


def test_protected_only_page_requires_explicit_ocr_evidence(tmp_path):
    from paperlocale.source_layout import extract_layout
    source = tmp_path / 'protected-only.pdf'
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100), False)
    pixmap.clear_with(200)
    with fitz.open() as document:
        page = document.new_page(width=300, height=400)
        page.insert_image(page.rect, pixmap=pixmap)
        document.save(source)
    detections = [{'page': 1, 'kind': 'figure',
                   'rect': [0, 0, 300, 400], 'confidence': .95}]
    unknown = extract_layout(source, detections, paragraph=True)
    assert any('没有可提取正文' in issue for issue in unknown['issues'])
    proven = extract_layout(source, detections, paragraph=True, protected_only_pages={1})
    assert not any('没有可提取正文' in issue for issue in proven['issues'])
    assert proven['protected_only_pages'] == [1]


def test_protected_only_plan_cannot_forge_external_evidence(tmp_path):
    from paperlocale.source_layout import extract_layout, load_plan, save_json
    source = tmp_path / 'protected-only.pdf'
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100), False)
    pixmap.clear_with(200)
    with fitz.open() as document:
        page = document.new_page(width=300, height=400)
        page.insert_image(page.rect, pixmap=pixmap)
        document.save(source)
    detections = [{'page': 1, 'kind': 'figure',
                   'rect': [0, 0, 300, 400], 'confidence': .95}]
    plan = extract_layout(source, detections, paragraph=True, protected_only_pages={1})
    path = tmp_path / 'plan.json'
    save_json(path, plan)
    load_plan(source, path, detections, paragraph=True, protected_only_pages={1})
    with pytest.raises(ValueError, match='自动版面计划'):
        load_plan(source, path, detections, paragraph=True, protected_only_pages=set())
    plan['protected_only_pages'] = []
    save_json(path, plan)
    with pytest.raises(ValueError, match='自动版面计划'):
        load_plan(source, path, detections, paragraph=True, protected_only_pages={1})


def test_oversized_native_table_cannot_swallow_qualified_caption(tmp_path, monkeypatch):
    from paperlocale.source_layout import extract_layout, load_plan, save_json
    from paperlocale.safe_text import prepare_source_layer, safe_erase_rectangles, verify_text_erased
    source = tmp_path / 'oversized-table.pdf'
    with fitz.open() as document:
        page = document.new_page(width=420, height=500)
        page.insert_text((20, 30), 'Table 1: A caption outside both real tables', fontsize=8)
        page.draw_rect(fitz.Rect(20, 45, 180, 140), color=(0, 0, 0), width=.5)
        page.insert_text((25, 60), 'left table', fontsize=8)
        page.draw_rect(fitz.Rect(240, 45, 400, 140), color=(0, 0, 0), width=.5)
        page.insert_text((245, 60), 'right table', fontsize=8)
        page.draw_rect(fitz.Rect(20, 170, 180, 250), color=(0, 0, 0), width=.5)
        page.insert_text((25, 185), 'lower figure', fontsize=8)
        page.insert_text((20, 270), 'Ordinary body text remains outside the candidate.', fontsize=9)
        document.save(source)
    false_table = SimpleNamespace(bbox=(10, 20, 402, 250),
                                  cells=[(10, 240, 240, 260), (240, 20, 402, 250)])
    monkeypatch.setattr(fitz.Page, 'find_tables',
                        lambda _page: SimpleNamespace(tables=[false_table]))
    page_number = SimpleNamespace(number=0)
    detections = [
        detection(page_number, (20, 45, 180, 140), kind='table'),
        detection(page_number, (240, 45, 400, 140), kind='table'),
        detection(page_number, (20, 170, 180, 250), kind='figure'),
        detection(page_number, (20, 20, 250, 38), kind='table_caption'),
    ]
    source_sha = __import__('hashlib').sha256(source.read_bytes()).hexdigest()
    plan = extract_layout(source, detections, paragraph=True)
    assert plan['native_table_prose_guard'] is True
    assert plan['native_table_extent_guard'] is True
    assert not any(region['kind'] == 'table' and region['rect'] == list(false_table.bbox)
                   for region in plan['protected_regions'])
    assert any(region['kind'] == 'table' and region['rect'] == [20, 45, 180, 140]
               for region in plan['protected_regions'])
    assert any(region['kind'] == 'table' and region['rect'] == [240, 45, 400, 140]
               for region in plan['protected_regions'])
    caption = next(block for block in plan['blocks']
                   if block['kind'] == 'caption' and block['text'].startswith('Table 1:'))
    assert caption['note_kind'] == 'table_note'
    caption_parts = [part for part in caption['parts'] if not part['fixed']]
    assert safe_erase_rectangles(caption_parts, plan['protected_regions'], source)
    path = tmp_path / 'plan.json'
    save_json(path, plan)
    assert load_plan(source, path, detections, paragraph=True)[0] == plan
    erased = prepare_source_layer(source, caption_parts, plan['protected_regions'],
                                  safe_erase_rectangles(caption_parts, plan['protected_regions'], source))
    with fitz.open(stream=erased, filetype='pdf') as output:
        verify_text_erased(output[0], caption_parts, plan['protected_regions'], source)
    assert __import__('hashlib').sha256(source.read_bytes()).hexdigest() == source_sha


def test_native_table_extent_preserves_true_large_and_multi_table_pages():
    from paperlocale.source_layout import _native_table_extent
    document = fitz.open()
    page = document.new_page(width=400, height=500)
    page.insert_text((110, 70), 'owned heading', fontsize=10)
    page.insert_text((110, 150), 'table text', fontsize=10)
    page.insert_text((110, 350), 'second table text', fontsize=10)
    table = SimpleNamespace(bbox=(100, 30, 300, 400), cells=[
        (100, 30, 300, 80), (110, 80, 290, 200), (110, 300, 290, 390)])
    visual = detection(page, (110, 100, 290, 190))
    second = detection(page, (110, 300, 290, 390))
    assert _native_table_extent(page, table, [visual, second]) == fitz.Rect(table.bbox)
    # A real large table can own all words outside a smaller visual detection.
    table.cells = [(100, 30, 300, 400)]
    assert _native_table_extent(page, table, [visual]) == fitz.Rect(table.bbox)
    document.close()


def test_real_native_table_with_caption_overlap_remains_protected():
    from paperlocale.source_layout import _native_table_extent
    document = fitz.open()
    page = document.new_page(width=400, height=300)
    page.insert_text((120, 70), 'owned heading', fontsize=10)
    page.insert_text((120, 130), 'table text', fontsize=10)
    table = SimpleNamespace(bbox=(100, 40, 300, 180), cells=[
        (100, 40, 300, 90), (100, 90, 300, 180)])
    visual = detection(page, (110, 90, 290, 170))
    caption = detection(page, (95, 35, 305, 95), kind='table_caption')
    figure = detection(page, (290, 160, 310, 190), kind='figure')
    assert _native_table_extent(page, table, [visual, caption, figure]) == fitz.Rect(table.bbox)
    document.close()


def test_central_visual_detection_keeps_two_cell_margin_words():
    from paperlocale.source_layout import _native_table_extent
    document = fitz.open()
    page = document.new_page(width=400, height=300)
    page.insert_text((110, 60), 'owned heading', fontsize=10)
    page.insert_text((120, 150), 'table text', fontsize=10)
    table = SimpleNamespace(bbox=(100, 40, 300, 180), cells=[
        (100, 40, 300, 90), (100, 90, 300, 180)])
    visual = detection(page, (110, 90, 290, 170))
    assert _native_table_extent(page, table, [visual]) == fitz.Rect(table.bbox)
    document.close()


def test_native_table_guard_flags_round_trip_every_combination(tmp_path, monkeypatch):
    from paperlocale.source_layout import extract_layout, load_plan, save_json
    source = tmp_path / 'guard-flags.pdf'
    with fitz.open() as document:
        page = document.new_page(width=240, height=200)
        page.insert_text((20, 100), 'A complete body line with require and the words.', fontsize=10)
        document.save(source)
    table = SimpleNamespace(bbox=(130, 86, 210, 110),
                            cells=[(130, 86, 175, 110), (175, 86, 210, 110)])
    monkeypatch.setattr(fitz.Page, 'find_tables',
                        lambda _page: SimpleNamespace(tables=[table]))
    detections = [{'page': 1, 'kind': 'plain text', 'rect': [10, 80, 230, 120], 'confidence': .95}]
    path = tmp_path / 'plan.json'
    for prose in (False, True):
        for extent in (False, True):
            plan = extract_layout(source, detections, paragraph=True,
                                  native_table_prose_guard=prose,
                                  native_table_extent_guard=extent)
            assert plan.get('native_table_prose_guard', False) is prose
            assert plan.get('native_table_extent_guard', False) is extent
            save_json(path, plan)
            assert load_plan(source, path, detections, paragraph=True)[0] == plan


def test_competing_qualified_visual_extents_keep_detector_bbox():
    document = fitz.open()
    page = document.new_page(width=400, height=400)
    page.insert_text((120, 100), 'table text', fontsize=10)
    table = SimpleNamespace(bbox=(100, 30, 300, 200), cells=[
        (110, 30, 290, 70), (110, 70, 290, 110), (110, 110, 290, 190)])
    visual = (110, 70, 290, 190)
    other = (111, 71, 289, 189)
    assert _table_extent(page, table, [detection(page, visual), detection(page, other, kind='figure')]) == fitz.Rect(100, 30, 300, 200)
    assert _table_extent(page, table, [detection(page, visual), detection(page, visual, kind='figure')]) == fitz.Rect(visual)
