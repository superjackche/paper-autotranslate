import json
import fcntl
import multiprocessing
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import fitz

from paddle_preprocess import add_text_layer, prepare, recognize


class PaddlePreprocessTests(unittest.TestCase):
    def test_gateway_scan_can_enter_while_another_gateway_scan_holds_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'scan.pdf'
            with fitz.open() as doc:
                doc.new_page(width=600, height=800)
                doc.save(source)
            cache = root / 'cache'
            cache.mkdir()
            settings = {'cache_root': str(cache), 'model': 'vl', 'text_model': 'ocr',
                        'options': {}, 'text_options': {}, 'dpi': 144, 'ocr_gateway': {'client': 'fixture'}}
            context = multiprocessing.get_context('fork')
            reached_gateway = context.Event()

            def child():
                layout = {'width': 1200, 'height': 1600, 'parsing_res_list': []}
                text = {'rec_texts': ['Searchable'], 'rec_boxes': [[50, 50, 400, 100]]}

                def recognize(*_args):
                    reached_gateway.set()
                    yield 0, layout, text, 'Searchable'

                with patch('paddle_preprocess.gateway_results', side_effect=recognize):
                    prepare(source, settings, Path('no-token'))

            with (cache / 'ocr-admission.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_SH)
                process = context.Process(target=child)
                process.start()
                try:
                    self.assertTrue(reached_gateway.wait(timeout=3))
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                    process.join(timeout=5)
                    if process.is_alive():
                        process.terminate()
                        process.join()
            self.assertEqual(process.exitcode, 0)

    def test_other_scan_process_waits_for_shared_ocr_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory);source = root / 'scan.pdf'
            with fitz.open() as doc:
                doc.new_page(width=600,height=800);doc.save(source)
            cache = root / 'cache';cache.mkdir()
            config = {'cache_root':str(cache),'model':'vl','text_model':'ocr',
                      'options':{},'text_options':{},'dpi':144,'max_parallel_ocr_jobs':2}
            context = multiprocessing.get_context('fork')
            started, called = context.Event(), context.Event()
            def child():
                def remote(image, folder, config, batch, token, textline=False):
                    called.set()
                    parsed = ({'rec_texts':['Source text'],'rec_boxes':[[50,50,400,100]]}
                              if textline else {'width':1200,'height':1600,'parsing_res_list':[]})
                    return {'pages':[{'pruned_result':parsed,'markdown_text':'Source text'}]}
                with patch('paddle_preprocess.recognize_remote', side_effect=remote):
                    started.set();prepare(source,config,Path('no-token'))
            with (cache / 'ocr-admission.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                process = context.Process(target=child);process.start()
                try:
                    self.assertTrue(started.wait(timeout=3))
                    self.assertFalse(called.wait(timeout=1))
                finally:
                    fcntl.flock(lock,fcntl.LOCK_UN)
                    process.join(timeout=5)
                    if process.is_alive():process.terminate();process.join()
            self.assertEqual(process.exitcode,0)
            self.assertTrue(called.is_set())

    def test_same_pdf_with_new_filename_reuses_verified_ocr(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'original.pdf'
            with fitz.open() as doc:
                doc.new_page(width=600, height=800)
                doc.save(source)
            renamed = source.with_name('source.pdf')
            renamed.write_bytes(source.read_bytes())
            config = {'cache_root': str(Path(directory) / 'cache'), 'model': 'vl',
                      'text_model': 'ocr', 'options': {}, 'text_options': {},
                      'dpi': 144, 'max_parallel_ocr_jobs': 2}
            def remote(image, folder, config, batch, token, textline=False):
                parsed = ({'rec_texts': ['Source text'], 'rec_boxes': [[50,50,400,100]]}
                          if textline else {'width': 1200, 'height': 1600, 'parsing_res_list': []})
                return {'pages': [{'pruned_result': parsed, 'markdown_text': 'Source text'}]}
            with patch('paddle_preprocess.recognize_remote', side_effect=remote) as recognize_mock:
                first, _ = prepare(source, config, Path('no-token'))
                second, changed = prepare(renamed, config, Path('no-token'))
            self.assertTrue(changed)
            self.assertEqual(second.name, renamed.name)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            self.assertEqual(recognize_mock.call_count, 2)

    def test_text_layer_is_searchable_without_changing_visible_page(self):
        with fitz.open() as document:
            page = document.new_page(width=600, height=800)
            page.draw_rect(fitz.Rect(20, 20, 580, 780), fill=(0.9, 0.95, 1))
            before = page.get_pixmap().samples
            parsed = {'width': 1200, 'height': 1600, 'parsing_res_list': [
                {'block_label': 'text', 'block_content': 'Searchable 中文 OCR',
                 'block_bbox': [100, 100, 1000, 250], 'group_id': 0}]}
            lines = {'rec_texts':['Searchable 中文 OCR'], 'rec_boxes':[[100,100,1000,250]]}
            self.assertGreater(add_text_layer(page, parsed, lines), 0)
            self.assertIn('Searchable', page.get_text())
            self.assertIn('中文', page.get_text())
            self.assertEqual(page.get_pixmap().samples, before)

    def test_inline_formula_is_one_invisible_protected_glyph(self):
        with fitz.open() as document:
            page = document.new_page()
            before = page.get_pixmap().samples
            parsed = {'width': 600, 'height': 800, 'parsing_res_list': [
                {'block_label': 'text', 'block_content': r'Matrices $W_i^Q$, $\frac{a_i}{b^2}$ and $\sqrt{d_{model}}$.',
                 'block_bbox': [50, 50, 550, 100]}]}
            lines = {'rec_texts': ['Matrices W Q and Vdmodel.'], 'rec_boxes': [[50, 50, 550, 100]]}
            add_text_layer(page, parsed, lines)
            self.assertEqual(page.get_pixmap().samples, before)
            trace = page.get_texttrace()
            math = [span for span in trace if span['font'].startswith('ZoteroMath')]
            self.assertEqual(len(math), 3)
            self.assertTrue(all(len(span['chars']) == 1 for span in math))
            self.assertIn('Matrices', page.get_text())
            self.assertNotIn('Vdmodel', page.get_text())

    def test_display_formula_and_number_remain_in_original_image(self):
        with fitz.open() as document:
            page = document.new_page()
            parsed = {'width': 600, 'height': 800, 'parsing_res_list': [
                {'block_label': 'display_formula', 'block_bbox': [50, 50, 450, 100]},
                {'block_label': 'formula_number', 'block_bbox': [500, 50, 550, 100]}]}
            lines = {'rec_texts': ['x2+y2', '(2)'], 'rec_boxes': [[50,50,450,100], [500,50,550,100]]}
            self.assertEqual(add_text_layer(page, parsed, lines), 0)
            self.assertEqual(page.get_text(), '')

    def test_two_cloud_jobs_overlap_and_pdf_pages_keep_order(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'scan.pdf'
            with fitz.open() as doc:
                doc.new_page(width=600, height=800)
                doc.new_page(width=600, height=800)
                doc.save(source)
            config = {'cache_root': str(Path(directory) / 'cache'), 'model': 'vl',
                      'text_model': 'ocr', 'options': {}, 'text_options': {},
                      'dpi': 144, 'max_parallel_ocr_jobs': 2}
            barrier, lock = threading.Barrier(2), threading.Lock()
            active, peak = 0, 0
            def remote(image, folder, config, batch, token, textline=False):
                nonlocal active, peak
                number = int(folder.parent.name.split('-')[-1])
                with lock:
                    active += 1
                    peak = max(peak, active)
                barrier.wait(timeout=3)
                with lock:
                    active -= 1
                parsed = ({'rec_texts': [f'Page {number}'], 'rec_boxes': [[50,50,400,100]]}
                          if textline else {'width': 1200, 'height': 1600, 'parsing_res_list': []})
                return {'pages': [{'pruned_result': parsed, 'markdown_text': f'Page {number}'}]}
            with patch('paddle_preprocess.recognize_remote', side_effect=remote):
                output, changed = prepare(source, config, Path('no-token'))
            self.assertTrue(changed)
            self.assertEqual(peak, 2)
            with fitz.open(output) as doc:
                self.assertIn('Page 1', doc[0].get_text())
                self.assertIn('Page 2', doc[1].get_text())

    def test_digital_pdf_does_not_need_cloud_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'digital.pdf'
            with fitz.open() as document:
                document.new_page().insert_text((50, 50), 'Already searchable')
                document.save(source)
            self.assertEqual(prepare(source, {}, Path('no-such-token')), (source, False))

    def test_invalid_coordinates_stop_processing(self):
        with fitz.open() as document:
            page = document.new_page()
            parsed = {'width': 600, 'height': 800, 'parsing_res_list': [
                {'block_label': 'text', 'block_content': 'Outside page',
                 'block_bbox': [100, 100, 700, 200]}]}
            with self.assertRaisesRegex(ValueError, 'outside the page'):
                add_text_layer(page, parsed, {'rec_texts':['Outside page'], 'rec_boxes':[[100,100,700,200]]})

    def test_existing_failed_cloud_job_is_not_resubmitted(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'job.json').write_text(json.dumps({'job_id': 'accepted-job'}))
            client = Mock()
            client.wait_document_parsing_result.side_effect = RuntimeError('provider failed')
            with self.assertRaisesRegex(RuntimeError, 'provider failed'):
                recognize(client, folder / 'input.png', folder, {}, 'batch')
            client.submit_document_parsing.assert_not_called()


if __name__ == '__main__':
    unittest.main()
