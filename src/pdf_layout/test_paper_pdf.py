import asyncio
import importlib.util
import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace as NS

import pymupdf as fitz
from paper_pdf import (
    NUMERIC_CELL,
    axis_size,
    completed_stream,
    install_repairs,
    merge_captions,
    rotated_lines,
    snapshot_chars,
    supplement_pdf,
)


class LayoutTests(unittest.TestCase):
    def test_model_tracker_records_response_model(self):
        from types import SimpleNamespace as NS

        from paper_pdf import append_model, track_client_models

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.jsonl"
            calls = []

            def create(**kwargs):
                calls.append(kwargs)
                return NS(model="Index-Translate-9B")

            client = NS(chat=NS(completions=NS(create=create)))
            track_client_models(client, path)
            self.assertEqual(
                client.chat.completions.create(model="requested").model,
                "Index-Translate-9B",
            )
            append_model(path, "Index-Translate-35B-A3B")
            append_model(path, None)
            self.assertEqual(
                [json.loads(line)["model"] for line in path.read_text().splitlines()],
                ["Index-Translate-9B", "Index-Translate-35B-A3B"],
            )

    def test_narrow_axis_fits_descender_as_well_as_text_length(self):
        document = fitz.open()
        page = document.new_page()
        font = fitz.Font("china-s")
        page.insert_font(fontname="PaperAxis", fontbuffer=font.buffer)
        available = fitz.Rect(10, 10, 19.8225, 63.9297)
        text = "Δ 准确率 (pp)"
        size = axis_size(available, text, 6.7146, font)
        self.assertGreaterEqual(
            page.insert_textbox(
                available, text, fontsize=size, fontname="PaperAxis", rotate=90
            ),
            0,
        )

    def test_completion_waits_for_native_cleanup_and_postprocessing(self):
        order = []

        async def native(settings, file):
            try:
                yield {"type": "finish", "translate_result": "result"}
            finally:
                order.append("native_closed")

        def postprocess(result, settings, file):
            self.assertEqual(order, ["native_closed"])
            order.append("postprocessed")

        async def consume():
            return [
                event
                async for event in completed_stream(native, None, None, postprocess)
            ]

        events = asyncio.run(consume())
        self.assertEqual(order, ["native_closed", "postprocessed"])
        self.assertEqual([x["type"] for x in events], ["finish"])

    def test_postprocessing_failure_never_emits_success(self):
        async def native(settings, file):
            yield {"type": "finish", "translate_result": "result"}

        def postprocess(*args):
            raise ValueError("postprocessing failed")

        seen = []

        async def consume():
            async for event in completed_stream(native, None, None, postprocess):
                seen.append(event)

        with self.assertRaisesRegex(ValueError, "postprocessing failed"):
            asyncio.run(consume())
        self.assertEqual(seen, [])

    def test_snapshot_does_not_recurse_into_immutable_graphics_instructions(self):
        @dataclass
        class Instruction:
            previous: object = None

        instructions = None
        for _ in range(2000):
            instructions = Instruction(instructions)
        char = NS(
            box=NS(x=1),
            visual_bbox=NS(box=NS(x=2)),
            pdf_style=NS(
                graphic_state=NS(passthrough_per_char_instruction=instructions)
            ),
        )
        result = snapshot_chars([char])[0]
        self.assertIsNot(result, char)
        self.assertIsNot(result.box, char.box)
        self.assertIsNot(result.pdf_style, char.pdf_style)
        self.assertIs(
            result.pdf_style.graphic_state.passthrough_per_char_instruction,
            instructions,
        )

    def test_caption_fragment_merges_without_merging_neighbour(self):
        box = lambda a, b, c, d: NS(x=a, y=b, x2=c, y2=d)
        para = lambda text, bounds: NS(
            unicode=text,
            box=bounds,
            xobj_id=0,
            layout_label="figure_caption",
            pdf_paragraph_composition=[text],
        )
        parent = para("Cost for GLM,", box(10, 10, 300, 60))
        child = para("more for Kimi.", box(150, 10, 290, 20))
        neighbour = para("Another caption.", box(310, 10, 500, 60))
        page = NS(pdf_paragraph=[parent, child, neighbour])
        merge_captions(page)
        self.assertEqual(page.pdf_paragraph, [parent, neighbour])
        self.assertEqual(parent.unicode, "Cost for GLM, more for Kimi.")

    def test_numeric_cells_only(self):
        for text in ["∼ 150K", "1.05M", "$2.5", "200K", "3.6×", "42%"]:
            self.assertIsNotNone(NUMERIC_CELL.fullmatch(text))
        for text in ["150K tokens", "Figure 1", "GLM 5.2", "1M output tokens"]:
            self.assertIsNone(NUMERIC_CELL.fullmatch(text))

    @unittest.skipUnless(
        importlib.util.find_spec("babeldoc"), "native engine environment required"
    )
    def test_user_terminology_overrides_auto_extraction(self):
        from babeldoc.format.pdf.translation_config import SharedContextCrossSplitPart
        from babeldoc.glossary import Glossary, GlossaryEntry

        install_repairs()
        context = SharedContextCrossSplitPart()
        context.user_glossaries = [Glossary("user", [GlossaryEntry("token", "token")])]
        context.auto_extracted_glossary = Glossary(
            "auto",
            [GlossaryEntry("TOKEN", "令牌"), GlossaryEntry("attention", "注意力")],
        )
        merged = context.get_glossaries_for_translation(True)
        self.assertEqual(
            [(e.source, e.target) for e in merged[0].entries],
            [("token", "token"), ("attention", "注意力")],
        )

    def test_rotated_label_replacement_preserves_chart_and_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = fitz.open()
            page = source.new_page(width=300, height=400)
            page.insert_text(
                (30, 180), "cost per 1M output tokens", fontsize=8, rotate=90
            )
            page.draw_rect((50, 50, 250, 200), color=(1, 0, 0))
            page.insert_text((70, 220), "Project link")
            page.insert_link(
                {
                    "kind": fitz.LINK_URI,
                    "from": fitz.Rect(70, 210, 130, 225),
                    "uri": "https://example.org/paper",
                }
            )
            source = fitz.open(stream=source.tobytes(), filetype="pdf")
            target = Path(tmp) / "mono.pdf"
            source.save(target)
            # Match native output behaviour: it dropped the annotation, not the label.
            output = fitz.open(target)
            for link in output[0].get_links():
                output[0].delete_link(link)
            output.saveIncr()
            output.close()
            original_drawing = source[0].get_drawings()[0]["rect"]
            self.assertEqual(len(list(rotated_lines(source[0]))), 1)
            supplement_pdf(
                target,
                source,
                {"cost per 1M output tokens": "每百万输出 token 成本"},
                False,
                NS(use_alternating_pages_dual=False, dual_translate_first=False),
                fitz.Font("china-s"),
            )
            result = fitz.open(target)
            self.assertIn("每百万输出 token 成本", result[0].get_text())
            self.assertNotIn("cost per", result[0].get_text())
            self.assertEqual(result[0].get_drawings()[0]["rect"], original_drawing)
            self.assertEqual(
                result[0].get_links()[0]["uri"], "https://example.org/paper"
            )

    def test_dual_repairs_only_translated_panel_in_either_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = fitz.open()
            page = source.new_page(width=200, height=300)
            page.insert_text((25, 180), "output tokens", fontsize=8, rotate=90)
            source = fitz.open(stream=source.tobytes(), filetype="pdf")
            for first in (False, True):
                with self.subTest(translate_first=first):
                    output = fitz.open()
                    page = output.new_page(width=400, height=300)
                    page.show_pdf_page(fitz.Rect(0, 0, 200, 300), source, 0)
                    page.show_pdf_page(fitz.Rect(200, 0, 400, 300), source, 0)
                    target = Path(tmp) / (str(first) + ".pdf")
                    output.save(target)
                    output.close()
                    supplement_pdf(
                        target,
                        source,
                        {"output tokens": "输出 token"},
                        True,
                        NS(
                            use_alternating_pages_dual=False, dual_translate_first=first
                        ),
                        fitz.Font("china-s"),
                    )
                    result = fitz.open(target)
                    offset = 0 if first else 200
                    translated = result[0].get_text(
                        clip=fitz.Rect(offset, 0, offset + 200, 300)
                    )
                    original = result[0].get_text(
                        clip=fitz.Rect(200 - offset, 0, 400 - offset, 300)
                    )
                    self.assertIn("输出 token", translated)
                    self.assertNotIn("output tokens", translated)
                    self.assertIn("output tokens", original)


if __name__ == "__main__":
    unittest.main()
