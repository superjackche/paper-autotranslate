"""Narrow, version-pinned repairs around the native BabelDOC pipeline."""

import argparse
import asyncio
import copy
import importlib.metadata
import io
import json
import os
import re
import sys
from pathlib import Path

import pymupdf as fitz

NUMERIC_CELL = re.compile(
    r"(?:[≈~∼<>≤≥±+−-]?\s*[$€£]?\s*\d[\d,]*(?:\.\d+)?\s*(?:[kKmMbBgGtT%×x])?|\d{4}-\d{1,2}-\d{1,2})"
)


def snapshot_chars(chars):
    """Copy mutable glyph fields, sharing immutable (possibly deeply linked) instructions."""
    result = []
    for char in chars:
        clone = copy.copy(char)
        clone.box = copy.copy(char.box)
        if char.visual_bbox:
            clone.visual_bbox = copy.copy(char.visual_bbox)
            clone.visual_bbox.box = copy.copy(char.visual_bbox.box)
        if char.pdf_style:
            clone.pdf_style = copy.copy(char.pdf_style)
            clone.pdf_style.graphic_state = copy.copy(char.pdf_style.graphic_state)
        result.append(clone)
    return result


def contains(outer, inner):
    return (
        outer.x <= inner.x
        and outer.x2 >= inner.x2
        and outer.y <= inner.y
        and outer.y2 >= inner.y2
    )


def merge_captions(page):
    """A caption fragment wholly inside another caption belongs to that paragraph."""
    removed = set()
    for parent in page.pdf_paragraph:
        if (
            id(parent) in removed
            or parent.layout_label != "figure_caption"
            or not parent.box
        ):
            continue
        for child in page.pdf_paragraph:
            if (
                child is parent
                or id(child) in removed
                or child.layout_label != parent.layout_label
            ):
                continue
            if (
                child.xobj_id != parent.xobj_id
                or not child.box
                or not contains(parent.box, child.box)
            ):
                continue
            # Equal boxes are ambiguous; do not collapse two independent objects.
            if contains(child.box, parent.box):
                continue
            parent.pdf_paragraph_composition.extend(child.pdf_paragraph_composition)
            parent.unicode = (parent.unicode or "") + " " + (child.unicode or "")
            removed.add(id(child))
    page.pdf_paragraph = [p for p in page.pdf_paragraph if id(p) not in removed]


def paragraph_chars(paragraph):
    chars = []
    for comp in paragraph.pdf_paragraph_composition:
        if comp.pdf_line:
            chars.extend(comp.pdf_line.pdf_character)
        elif comp.pdf_character:
            chars.append(comp.pdf_character)
    return chars


def protect_literals(document, source):
    protected = []
    for page in document.page:
        original = source[page.page_number]
        links = [fitz.Rect(x["from"]) for x in original.get_links() if x.get("uri")]
        for paragraph in page.pdf_paragraph:
            text = (paragraph.unicode or "").strip()
            box = paragraph.box
            chars = paragraph_chars(paragraph)
            if not box or not chars or paragraph.vertical:
                continue
            rect = fitz.Rect(
                box.x,
                original.rect.height - box.y2,
                box.x2,
                original.rect.height - box.y,
            )
            # Preserve short link labels as source glyphs, keeping annotation coordinates valid.
            linked_line = rect.height < 20 and any(
                rect.intersects(link) for link in links
            )
            if NUMERIC_CELL.fullmatch(text) or linked_line:
                protected.append((paragraph, snapshot_chars(chars)))
    return protected


def restore_literals(protected):
    from babeldoc.format.pdf.document_il import PdfFormula, PdfParagraphComposition

    for paragraph, chars in protected:
        paragraph.pdf_paragraph_composition = [
            PdfParagraphComposition(
                pdf_formula=PdfFormula(
                    box=copy.deepcopy(paragraph.box), pdf_character=chars
                )
            )
        ]


def rendered_text(paragraph):
    parts = []
    for comp in paragraph.pdf_paragraph_composition:
        for name in ("pdf_line", "pdf_same_style_characters", "pdf_formula"):
            value = getattr(comp, name)
            if value:
                parts.extend(c.char_unicode or "" for c in value.pdf_character)
        if comp.pdf_character:
            parts.append(comp.pdf_character.char_unicode or "")
        if comp.pdf_same_style_unicode_characters:
            parts.append(comp.pdf_same_style_unicode_characters.unicode or "")
    return re.sub(r"[\s\x01]+", "", "".join(parts))


def rotated_lines(page):
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            dx, dy = line["dir"]
            if abs(dx) > 0.001 or abs(abs(dy) - 1) > 0.001:
                continue
            text = "".join(s["text"] for s in line["spans"]).strip()
            # Bibliographic arXiv stamps and numeric ticks are not natural-language labels.
            if not re.search(r"[A-Za-z]{2}", text) or "arXiv:" in text:
                continue
            span = line["spans"][0]
            yield line, text, span, 90 if dy < 0 else 270


def axis_size(available, text, original_size, font):
    # PyMuPDF textbox height includes one extra descender below the line advance.
    advance = font.ascender - font.descender
    if advance <= 1:
        advance = 1.2
    height_per_em = advance - font.descender
    size = min(
        original_size,
        available.height / font.text_length(text, fontsize=1),
        available.width / height_per_em,
    )
    return size if size == original_size else size * 0.999


def supplement_pdf(path, source, translations, dual, config, axis_font):
    """Restore native links and translate selectable rotated labels without rasterizing."""
    pdf = fitz.open(path)
    if config.use_alternating_pages_dual and dual:
        raise ValueError("Layout repairs require side-by-side bilingual output")
    if len(pdf) != len(source):
        raise ValueError("Layout repair page count mismatch")
    axis_buffer = None
    if translations:
        from fontTools.subset import Subsetter
        from fontTools.ttLib import TTFont

        font = TTFont(io.BytesIO(axis_font.buffer))
        subsetter = Subsetter()
        subsetter.populate(text="".join(translations.values()))
        subsetter.subset(font)
        buffer = io.BytesIO()
        font.save(buffer)
        axis_buffer = buffer.getvalue()
    for index, original in enumerate(source):
        page = pdf[index]
        width = original.rect.width
        offset = width if dual and not config.dual_translate_first else 0
        if (
            abs(page.rect.width - width * (2 if dual else 1)) > 1
            or abs(page.rect.height - original.rect.height) > 1
        ):
            raise ValueError("Unexpected PDF output geometry")
        additions = []
        for line, text, span, rotate in rotated_lines(original):
            translated = translations[text]
            rect = fitz.Rect(line["bbox"]) + (offset, 0, offset, 0)
            page.add_redact_annot(rect, fill=False, cross_out=False)
            additions.append((rect, translated, span, rotate))
        if additions:
            page.apply_redactions(images=0, graphics=0, text=0)
        for rect, text, span, rotate in additions:
            # Embed a real font so Latin in mixed labels keeps proportional spacing.
            page.insert_font(fontname="PaperAxis", fontbuffer=axis_buffer)
            color = fitz.sRGB_to_pdf(span["color"])
            available = rect + (-1, -0.5, 1, 0.5)
            size = axis_size(available, text, span["size"], axis_font)
            if (
                page.insert_textbox(
                    available,
                    text,
                    fontsize=size,
                    fontname="PaperAxis",
                    color=color,
                    rotate=rotate,
                    align=1,
                )
                < 0
            ):
                raise ValueError("Rotated translation does not fit its label box")
        # The native creator currently drops link annotations entirely. Restore both panels.
        for link in original.get_links():
            for shift in [0, width] if dual else [0]:
                restored = {k: v for k, v in link.items() if k not in ("xref", "id")}
                restored["from"] = fitz.Rect(link["from"]) + (shift, 0, shift, 0)
                translated_panel = not dual or shift == offset
                if translated_panel:
                    label = original.get_textbox(link["from"]).strip()
                    matches = page.search_for(label) if label else []
                    panel = fitz.Rect(offset, 0, offset + width, page.rect.height)
                    matches = [rect for rect in matches if panel.contains(rect)]
                    if not matches:
                        # No visible anchor survives: never attach an invisible, misplaced link.
                        continue
                    origin = (restored["from"].tl + restored["from"].br) / 2
                    restored["from"] = min(
                        matches, key=lambda r: abs(((r.tl + r.br) / 2) - origin)
                    )
                if restored.get("kind") == fitz.LINK_GOTO and isinstance(
                    restored.get("to"), fitz.Point
                ):
                    target_shift = source[restored["page"]].rect.width if shift else 0
                    restored["to"] = restored["to"] + (target_shift, 0)
                page.insert_link(restored)
    temporary = Path(path).with_suffix(".layout.pdf")
    pdf.save(temporary, garbage=4, deflate=True)
    pdf.close()
    temporary.replace(path)


def append_model(log_path, model):
    if not isinstance(model, str) or not model:
        return
    line = (json.dumps({"model": model}, ensure_ascii=False) + "\n").encode()
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def track_client_models(client, log_path):
    create = client.chat.completions.create

    def tracked_create(*args, **kwargs):
        response = create(*args, **kwargs)
        append_model(log_path, getattr(response, "model", None))
        return response

    client.chat.completions.create = tracked_create


def install_model_tracking():
    from pdf2zh_next.translator.translator_impl.openai import OpenAITranslator

    if getattr(OpenAITranslator, "_zotero_model_tracking", False):
        return
    original_init = OpenAITranslator.__init__

    def initialize(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        log_path = os.environ.get("ZOTERO_TRANSLATION_MODEL_LOG")
        if log_path:
            track_client_models(self.client, log_path)

    OpenAITranslator.__init__ = initialize
    OpenAITranslator._zotero_model_tracking = True


def install_repairs(policy=None):
    from babeldoc.format.pdf.document_il.midend.il_translator_llm_only import (
        ILTranslatorLLMOnly,
    )
    from babeldoc.format.pdf.document_il.midend.styles_and_formulas import (
        StylesAndFormulas,
    )
    from babeldoc.format.pdf.translation_config import SharedContextCrossSplitPart
    from babeldoc.glossary import Glossary
    from layout_policy import LayoutPolicy, install_layout_policy
    from typography import install_typography

    install_typography()
    install_layout_policy(policy or LayoutPolicy())

    def glossaries(self, auto_extract_enabled):
        with self._lock:
            entries = [
                entry for glossary in self.user_glossaries for entry in glossary.entries
            ]
            if self.auto_extracted_glossary:
                entries.extend(self.auto_extracted_glossary.entries)
            # Glossary deduplicates normalized sources in order: explicit user terms win.
            return [Glossary("Document terminology", entries)] if entries else []

    SharedContextCrossSplitPart.get_glossaries_for_translation = glossaries
    install_model_tracking()

    original_styles = StylesAndFormulas.process
    original_glyphs = {}

    def styles(self, document):
        from typography import build_font_catalog

        engine_file = self.translation_config.get_working_file_path("input.pdf")
        if not engine_file.exists():
            engine_file = self.translation_config.input_file
        with fitz.open(engine_file) as engine_source:
            build_font_catalog(self.translation_config, document, engine_source)
        with fitz.open(self.translation_config.input_file) as source:
            for page in document.page:
                merge_captions(page)
            original_glyphs.clear()
            for page in document.page:
                for paragraph in page.pdf_paragraph:
                    chars = paragraph_chars(paragraph)
                    if chars:
                        original_glyphs[id(paragraph)] = (
                            re.sub(r"\s+", "", paragraph.unicode or ""),
                            snapshot_chars(chars),
                            paragraph.unicode,
                            copy.copy(paragraph.box) if paragraph.box else None,
                        )
            protected = protect_literals(document, source)
        original_styles(self, document)
        restore_literals(protected)

    StylesAndFormulas.process = styles
    original_il_translate = ILTranslatorLLMOnly.translate

    def il_translate(self, document):
        self.translation_config._zotero_original_paragraphs = {
            key: (value[1], value[2], value[3])
            for key, value in original_glyphs.items()
        }
        result = original_il_translate(self, document)
        unchanged = []
        for page in document.page:
            for paragraph in page.pdf_paragraph:
                original = original_glyphs.get(id(paragraph))
                if original and rendered_text(paragraph) == original[0]:
                    unchanged.append((paragraph, original[1]))
        restore_literals(unchanged)
        original_glyphs.clear()
        return result

    ILTranslatorLLMOnly.translate = il_translate


def supplement_result(result, settings, file):
    from types import SimpleNamespace

    from babeldoc.assets.assets import get_font_and_metadata
    from pdf2zh_next.translator import get_translator

    translator = get_translator(settings)
    config = SimpleNamespace(
        use_alternating_pages_dual=settings.pdf.use_alternating_pages_dual,
        dual_translate_first=settings.pdf.dual_translate_first,
    )
    font_path, _ = get_font_and_metadata("SourceHanSerifCN-Regular.ttf")
    axis_font = fitz.Font(fontfile=str(font_path))
    with fitz.open(file) as source:
        translations = {}
        for page in source:
            for _, text, _, _ in rotated_lines(page):
                if text not in translations:
                    prompt = (
                        settings.translation.custom_system_prompt
                        + "\n"
                        + "Translate this chart label into "
                        + settings.translation.lang_out
                        + ". Keep numbers and units. Return the concise translated label only:\n"
                        + text
                    )
                    translations[text] = " ".join(
                        translator.llm_translate(prompt).split()
                    )
                    if not translations[text]:
                        raise ValueError("Empty rotated-label translation")
        seen = set()
        for attr, dual in [
            ("mono_pdf_path", False),
            ("dual_pdf_path", True),
            ("no_watermark_mono_pdf_path", False),
            ("no_watermark_dual_pdf_path", True),
        ]:
            path = getattr(result, attr)
            if path and str(path) not in seen:
                supplement_pdf(path, source, translations, dual, config, axis_font)
                seen.add(str(path))


async def completed_stream(
    native_stream, settings, file, postprocess=supplement_result
):
    """Finish the native subprocess before postprocessing; emit success only afterwards."""
    stream = native_stream(settings, file)
    completion = None
    try:
        async for event in stream:
            if event["type"] == "finish":
                completion = event
            else:
                yield event
    finally:
        await stream.aclose()
    if completion is None:
        raise RuntimeError("Native translation did not produce a completion result")
    await asyncio.to_thread(postprocess, completion["translate_result"], settings, file)
    yield completion


def install_completion_repairs():
    from pdf2zh_next import high_level as native
    from pdf2zh_next import main as native_main

    native_stream = native.do_translate_async_stream

    def stream(settings, file):
        return completed_stream(native_stream, settings, file)

    native.do_translate_async_stream = stream
    native_files = native_main.do_translate_file_async

    async def strict_files(settings, ignore_error=False):
        return await native_files(settings, ignore_error=False)

    native_main.do_translate_file_async = strict_files


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--settings", required=True, type=Path)
    args, native_args = parser.parse_known_args()
    settings = json.loads(args.settings.read_text())
    for package, version in settings["versions"].items():
        if importlib.metadata.version(package) != version:
            raise ValueError("Unsupported layout engine version: " + package)
    install_repairs()
    install_completion_repairs()
    layout = settings.get("layout", {})
    from layout_policy import LayoutPolicy, install_layout_policy

    install_layout_policy(
        LayoutPolicy(
            minimum_scale=layout.get("minimum_scale", 0.6),
            expand_before_shrink=layout.get("expand_before_shrink", True),
            harmonize_document_scale=layout.get("harmonize_document_scale", False),
        )
    )
    sys.argv = [sys.argv[0], *native_args, "--custom-system-prompt", settings["prompt"]]
    if settings.get("glossary_file"):
        sys.argv.extend(["--glossaries", settings["glossary_file"]])
    from pdf2zh_next.main import cli

    cli()


if __name__ == "__main__":
    main()
