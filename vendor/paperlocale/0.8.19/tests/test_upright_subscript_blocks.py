"""Cross-block upright subscripts require real lowered-script geometry."""
import copy
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.source_layout import (_join_base_superscript_blocks,
                                       _join_scripted_native_blocks,
                                       _join_upright_subscript_blocks,
                                       extract_layout, load_plan, save_json,
                                       units_from_plan)


def line(text, x, baseline, size, *, font='Times-Roman', flags=0, width=None):
    width = width if width is not None else (.5 * size if size == 10 else .2 * size)
    chars = [{'c': value, 'bbox': [x+i*width, baseline-size,
                                   x+(i+1)*width, baseline+.8*size],
              'origin': [x+i*width, baseline]} for i, value in enumerate(text)]
    return {'dir': (1, 0), 'bbox': [x, baseline-size, x+len(text)*width, baseline+.8*size],
            'spans': [{'font': font, 'flags': flags, 'size': size,
                                    'origin': [x, baseline], 'chars': chars}]}


def scripted_lines():
    upper = {'dir': (1, 0), 'spans': [
        line('f', 105, 100, 10, font='Times-Bold', flags=16)['spans'][0],
        line('(m)', 108, 96, 7)['spans'][0],
    ]}
    lower = line('in', 111.5, 103, 7)
    return upper, lower


class UprightSubscriptBlockTests(unittest.TestCase):
    def test_cross_block_upright_subscript_joins_and_preserves_characters(self):
        upper, lower = scripted_lines()
        before = copy.deepcopy((upper, lower))
        self.assertTrue(_join_upright_subscript_blocks(upper, lower))
        self.assertEqual((upper, lower), before)

    def test_ordinary_same_size_or_same_baseline_prose_does_not_join(self):
        for size, baseline, x in ((10, 100, 118), (7, 100, 118), (7, 103, 150)):
            with self.subTest(size=size, baseline=baseline, x=x):
                upper, _ = scripted_lines()
                self.assertFalse(_join_upright_subscript_blocks(
                    upper, line('int', x, baseline, size)))

    def test_ordinary_prose_letter_is_not_a_math_base(self):
        previous = line('a', 100, 100, 10)
        following = line('(1)', 103, 94, 7)
        self.assertIsNone(_join_base_superscript_blocks(previous, following))

    def test_same_block_superscript_and_subscript_both_join(self):
        previous = {'lines': [line('f', 100, 100, 10, font='Times-Bold', flags=16)],
                    'bbox': [100, 90, 103, 103]}
        following = {'lines': [line('(m)', 103, 94, 7), line('in', 106.5, 103, 7)],
                     'bbox': [103, 87, 110, 105]}
        moved = 0
        while following['lines'] and _join_scripted_native_blocks(previous, following):
            moved += 1
        self.assertEqual(moved, 2)
        self.assertFalse(following['lines'])
        self.assertTrue(all(c.get('_plain_math') for line in previous['lines']
                            for span in line['spans'] for c in span['chars']))

    def test_pdf_fixed_anchor_and_normal_prose_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'cross-block.pdf'
            with fitz.open() as doc:
                page = doc.new_page(width=300, height=200)
                page.insert_text((40, 100), 'Here,', fontsize=10, fontname='tiro')
                page.insert_text((70, 100), 'f', fontsize=10, fontname='tibo')
                page.insert_text((75, 94), '(m)', fontsize=7, fontname='tiro')
                page.insert_text((85.5, 103), 'in', fontsize=7, fontname='tiro')
                page.insert_text((110, 100), 'and out in prose.', fontsize=10,
                                 fontname='tiro')
                doc.save(source)
            plan = extract_layout(source, paragraph=True)
            units = units_from_plan(plan, paragraph=True)
            anchors = [a for u in units for a in u['anchors']]
            self.assertEqual([a['text'] for a in anchors], ['f(m)in'])
            self.assertTrue(any('and out in prose.' in u['source'] for u in units))
            self.assertFalse(any(b['page'] == 1 and b['text'] == 'in'
                                 for b in plan['blocks']))
            saved = Path(directory) / 'plan.json'
            save_json(saved, plan)
            self.assertEqual(load_plan(source, saved, paragraph=True)[0], plan)

    def test_revision_eleven_replays_unjoined_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'old-plan.pdf'
            with fitz.open() as doc:
                page = doc.new_page(width=300, height=200)
                page.insert_text((40, 100), 'Here,', fontsize=10, fontname='tiro')
                page.insert_text((70, 100), 'f', fontsize=10, fontname='tibo')
                page.insert_text((75, 94), '(m)', fontsize=7, fontname='tiro')
                page.insert_text((85.5, 103), 'in', fontsize=7, fontname='tiro')
                doc.save(source)
            old = extract_layout(source, paragraph=True, script_geometry=11)
            saved = Path(directory) / 'old-plan.json'
            save_json(saved, old)
            replayed, _ = load_plan(source, saved, paragraph=True)
            self.assertEqual(replayed, old)
            self.assertEqual(old['script_geometry_revision'], 11)
            self.assertTrue(any(b['text'] == 'in' for b in old['blocks']))
            current = extract_layout(source, paragraph=True)
            self.assertEqual(current['script_geometry_revision'], 12)
            self.assertFalse(any(b['text'] == 'in' for b in current['blocks']))


if __name__ == '__main__':
    unittest.main()
