"""Add PaddleOCR-VL text layers to image-only PDF pages before PDF2zh."""
import dataclasses
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys

import fitz


def sha256(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + '.part')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.chmod(0o600)
    temporary.replace(path)


def recognize(client, image, folder, config, batch, textline=False):
    """Resume accepted jobs; ambiguous or failed jobs never get resubmitted."""
    from paddleocr import PaddleOCRVLOptions, OCROptions
    folder.mkdir(mode=0o700, exist_ok=True)
    result_file, job_file, intent = (folder / n for n in ('result.json', 'job.json', 'intent.json'))
    if result_file.exists():
        return json.loads(result_file.read_text())
    if job_file.exists():
        job_id = json.loads(job_file.read_text())['job_id']
    elif intent.exists():
        jobs = client.get_batch_status(batch).jobs
        if len(jobs) != 1:
            raise RuntimeError('Ambiguous Paddle submission; inspect the cached intent before resubmitting')
        job_id = jobs[0].job_id
        write_json(job_file, {'job_id': job_id})
    else:
        write_json(intent, {'batch_id': batch, 'input_sha256': sha256(image)})
        submit = client.submit_ocr if textline else client.submit_document_parsing
        model = config['text_model'] if textline else config['model']
        options = OCROptions(**config['text_options']) if textline else PaddleOCRVLOptions(**config['options'])
        job = submit(file_path=str(image), model=model, options=options, batch_id=batch)
        job_id = job.job_id
        write_json(job_file, dataclasses.asdict(job))
    wait = client.wait_ocr_result if textline else client.wait_document_parsing_result
    result = dataclasses.asdict(wait(job_id))
    write_json(result_file, result)
    return result



def recognize_remote(image, folder, config, batch, token_file, textline=False):
    # Each worker owns its requests.Session; PDF rendering stays on the main thread.
    from paddleocr import PaddleOCRClient
    with PaddleOCRClient(
            token=token_file.read_text().strip(), base_url=config['base_url'],
            request_timeout=config['request_timeout_seconds'],
            poll_timeout=config['poll_timeout_seconds']) as client:
        # SDK 3.7.0 exposes no public polling-interval setting (version pinned).
        client._poller._initial_interval = config['poll_interval_seconds']
        client._poller._max_interval = config['poll_interval_seconds']
        return recognize(client, image, folder, config, batch, textline)


def gateway_results(
    source: Path, pages: list[int], gateway: dict[str, str], token_file: Path,
) -> Iterator[tuple[int, dict, dict, str]]:
    wanted = [number + 1 for number in pages]
    process = subprocess.run(
        [gateway['client'], '--url', gateway['url'], '--token-file',
         str(token_file.with_name('ocr_gateway_token')), 'zotero-pages', str(source),
         '--pages', ','.join(map(str, wanted))],
        stdout=subprocess.PIPE, text=True, check=True,
    )
    results = json.loads(process.stdout)
    if [row['number'] for row in results] != wanted:
        raise ValueError('OCR gateway results do not match the selected Zotero pages')
    for row in results:
        yield row['number'] - 1, row['layout'], row['text'], row['markdown']


def legacy_results(
    document: fitz.Document, pages: list[int], folder: Path, config: dict,
    token_file: Path, key: str,
) -> Iterator[tuple[int, dict, dict, str]]:
    parallel = config['max_parallel_ocr_jobs']
    with ThreadPoolExecutor(max_workers=parallel) as pool:
        for offset in range(0, len(pages), parallel):
            pending = []
            for number in pages[offset:offset + parallel]:
                print(f'PaddleOCR {config["model"]}: page {number + 1}/{len(document)}', flush=True)
                part = folder / f'page-{number + 1:06d}'
                part.mkdir(mode=0o700, exist_ok=True)
                image = part / 'input.png'
                if not image.exists():
                    document[number].get_pixmap(dpi=config['dpi']).save(image)
                batch = 'zt-' + hashlib.sha256((key + ':' + str(number)).encode()).hexdigest()[:24]
                layout = pool.submit(recognize_remote, image, part / 'layout', config, batch + '-l', token_file)
                text = pool.submit(recognize_remote, image, part / 'textline', config, batch + '-t', token_file, True)
                pending.append((number, layout, text))
            for number, layout, text in pending:
                result, text_result = layout.result(), text.result()
                if len(result['pages']) != 1 or len(text_result['pages']) != 1:
                    raise RuntimeError('Paddle result does not contain the requested single page')
                page_result = result['pages'][0]
                yield number, page_result['pruned_result'], text_result['pages'][0]['pruned_result'], page_result['markdown_text']


def add_text_layer(page, layout, lines):
    """Use VL layout masks and PP-OCRv6 line coordinates, retaining the scan."""
    width, height = layout['width'], layout['height']
    if width <= 0 or height <= 0:
        raise ValueError('Paddle returned invalid page dimensions')
    preserved = [fitz.Rect(b['block_bbox']) for b in layout['parsing_res_list']
                 if b['block_label'] in {'formula', 'display_formula', 'formula_number', 'table', 'image', 'figure', 'chart', 'aside_text'}]
    characters = 0
    math_blocks = [b for b in layout['parsing_res_list']
                   if b['block_label'] == 'text' and re.search(r'\$[^$]+\$', b['block_content'])]
    for block in math_blocks:
        from math_text_layer import add_math_text
        rect = fitz.Rect(block['block_bbox'])
        preserved.append(rect)
        characters += add_math_text(page, rect * fitz.Matrix(page.rect.width / width, page.rect.height / height),
                                    block['block_content'])
    for text, box in zip(lines['rec_texts'], lines['rec_boxes'], strict=True):
        rect = fitz.Rect(box)
        if rect.is_empty or rect.x0 < 0 or rect.y0 < 0 or rect.x1 > width or rect.y1 > height:
            raise ValueError('Paddle returned a bounding box outside the page')
        if any((rect & region).get_area() > rect.get_area() * 0.5 for region in preserved):
            continue
        if not text.strip():
            continue
        rect *= fitz.Matrix(page.rect.width / width, page.rect.height / height)
        font = fitz.Font('helv' if all(ord(c) < 256 for c in text) else 'cjk')
        size = min(14, rect.height * 0.8)
        while size >= 0.5:
            writer = fitz.TextWriter(page.rect)
            overflow = writer.fill_textbox(rect, text, font=font, fontsize=size, warn=None)
            if not overflow:
                writer.write_text(page, render_mode=3)
                break
            size *= 0.9
        else:
            raise ValueError('OCR line cannot fit its source rectangle without losing text')
        characters += len(text)
    return characters


def prepare(source, config, token_file):
    with fitz.open(source) as original:
        pages = [p.number for p in original if not p.get_text().strip()]
    if not pages:
        return source, False
    identity = {'source_sha256': sha256(source), 'model': config['model'],
                'options': config['options'], 'dpi': config['dpi'],
                'text_model': config['text_model'], 'text_options': config['text_options']}
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    folder = Path(config['cache_root']) / key
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        output = folder / 'searchable-math-v2' / source.name
        receipt = folder / 'complete-math-v2.json'
        if receipt.exists():
            expected = json.loads(receipt.read_text())
            if not output.exists():
                matches = [p for p in output.parent.glob('*.pdf')
                           if sha256(p) == expected['output_sha256']]
                if not matches:
                    raise RuntimeError('Verified cached searchable PDF is missing')
                output.hardlink_to(matches[0])
            if sha256(output) != expected['output_sha256']:
                raise RuntimeError('Cached searchable PDF checksum mismatch')
            print('PaddleOCR: using verified cached searchable PDF', flush=True)
            return output, True
        markdown, characters = [], 0
        gateway = config.get('ocr_gateway')
        # Preserve previously submitted provider jobs and completed searchable PDFs.
        prior_jobs = any(folder.glob('page-*/*/intent.json')) or any(folder.glob('page-*/*/job.json'))
        gateway_intent = folder / 'ocr-gateway-intent.json'
        if gateway_intent.exists() and not gateway:
            raise RuntimeError('Configure the OCR gateway to resume the submitted OCR jobs')
        use_gateway = bool(gateway and not prior_jobs)
        with (Path(config['cache_root']) / 'ocr-admission.lock').open('a') as admission, fitz.open(source) as document:
            # The gateway admits its own jobs. A legacy direct caller still needs exclusive access.
            fcntl.flock(admission, fcntl.LOCK_SH if use_gateway else fcntl.LOCK_EX)
            if use_gateway:
                if not gateway_intent.exists():
                    write_json(gateway_intent, {'source_sha256': identity['source_sha256'], 'schema_version': 1})
                results = gateway_results(source, pages, gateway, token_file)
            else:
                results = legacy_results(document, pages, folder, config, token_file, key)
            for number, layout, text, content in results:
                characters += add_text_layer(document[number], layout, text)
                markdown.append(f'<!-- Original PDF page {number + 1} -->\n' + content)
            if not characters:
                raise RuntimeError('PaddleOCR produced no text; translation was not started')
            output.parent.mkdir(mode=0o700, exist_ok=True)
            temporary = output.with_suffix('.part.pdf')
            document.save(temporary, garbage=4, deflate=True)
            temporary.replace(output)
        (folder / 'ocr.md').write_text('\n\n'.join(markdown))
        write_json(receipt, {**identity, 'ocr_pages': [p + 1 for p in pages],
                            'recognized_characters': characters, 'output_sha256': sha256(output)})
        return output, True


def main():
    config = json.loads(Path(os.environ['ZOTERO_PADDLE_CONFIG']).read_text())
    arguments = sys.argv[1:]
    if arguments and Path(arguments[0]).is_file():
        prepared, changed = prepare(Path(arguments[0]), config, Path(os.environ['PADDLEOCR_TOKEN_FILE']))
        arguments[0] = str(prepared)
        if changed:
            arguments = [a for a in arguments if a != '--auto-enable-ocr-workaround']
            arguments.extend(['--formular-font-pattern', 'ZoteroMath'])
            if '--ocr-workaround' not in arguments:
                arguments.append('--ocr-workaround')
    os.execv(config['pdf2zh_executable'], [config['pdf2zh_executable'], *arguments])


if __name__ == '__main__':
    main()
