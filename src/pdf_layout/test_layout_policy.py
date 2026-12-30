"""Deterministic tests for the paragraph layout policy (no cloud/native PDF I/O)."""

import sys
import unittest
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import layout_policy as lp


@dataclass
class Box:
    x: float
    y: float
    x2: float
    y2: float


@dataclass
class Unit:
    width: float
    height: float = 10
    can_passthrough: bool = False
    formular: object = None

    def render(self):
        return [f"char:{self.width}"], [f"curve:{self.width}"], [f"form:{self.width}"]


class Engine:
    def __init__(self, fits=None):
        self.is_cjk = True
        self.font_mapper = SimpleNamespace(fontid2font={})
        self.fits = fits or (lambda box, scale, mode: True)
        self.calls = []
        self.translation_config = SimpleNamespace()
        self.orders = []

    def preprocess_document(self, document, pbar):
        raise AssertionError("native method must be replaced")

    def get_max_right_space(self, current_box, page):
        raise AssertionError("native method must be replaced")

    def get_max_bottom_space(self, current_box, page):
        raise AssertionError("native method must be replaced")

    def _find_optimal_scale_and_layout(self, *args, **kwargs):
        raise AssertionError("native method must be replaced")

    def _layout_typesetting_units(self, units, box, scale, line_skip, paragraph, mode):
        original = paragraph.box
        paragraph.box = box
        try:
            self.calls.append((box.x, box.y, box.x2, box.y2, scale, mode))
            return units, self.fits(box, scale, mode)
        finally:
            paragraph.box = original

    def create_typesetting_units(self, paragraph, fonts):
        return list(paragraph.units)

    def create_passthrough_composition(self, units):
        return list(units)

    def render_paragraph(self, paragraph, page, fonts):
        raise AssertionError("native method must be replaced")

    def retypeset_with_precomputed_scale(self, paragraph, page, units, scale):
        self._find_optimal_scale_and_layout(paragraph, page, units, scale, True, True)

    def _update_paragraph_render_order(self, paragraph):
        self.orders.append(paragraph.pdf_paragraph_composition)


class Composition:
    def __init__(self, pdf_character):
        self.pdf_character = pdf_character


def paragraph(box=None):
    return SimpleNamespace(
        box=box or Box(10, 100, 110, 200),
        pdf_paragraph_composition=["source"],
        units=[Unit(20)],
        scale=None,
        optimal_scale=None,
        debug_id=None,
        first_line_indent=False,
    )


def page(paragraphs=(), **collections):
    values = dict(
        cropbox=SimpleNamespace(box=Box(0, 0, 1000, 1000)),
        pdf_font=[],
        pdf_xobject=[],
        pdf_paragraph=list(paragraphs),
        pdf_character=[],
        pdf_figure=[],
        pdf_form=[],
        pdf_curve=[],
    )
    values.update(collections)
    return SimpleNamespace(**values)


@contextmanager
def install(engine, policy=None):
    TestEngine = type("FakeTypesetting", (engine.__class__,), {})
    engine.__class__ = TestEngine
    il = SimpleNamespace(
        Box=Box,
        PdfParagraphComposition=Composition,
    )
    replacements = lp._make_replacements(
        {name: getattr(TestEngine, name) for name in lp._METHODS}, il
    )
    for name, replacement in replacements.items():
        setattr(TestEngine, name, replacement)
    with patch.object(lp, "_active_policy", policy or lp.LayoutPolicy()):
        yield engine


class LayoutPolicyTests(unittest.TestCase):
    def test_without_expansion_original_box_scale_one_precedes_shrink(self):
        engine = Engine(lambda box, scale, mode: scale < 1.0)
        p = paragraph()
        pg = page([p])
        with install(engine, lp.LayoutPolicy(expand_before_shrink=False)) as obj:
            scale, units = obj._find_optimal_scale_and_layout(
                p, pg, [Unit(20)], 1.0, True, True
            )
        self.assertEqual(scale, 0.95)
        self.assertEqual(engine.calls[0][:5], (10, 100, 110, 200, 1.0))
        self.assertEqual(engine.calls[1][:5], (10, 100, 110, 200, 0.95))
        self.assertEqual(p.scale, 0.95)
        self.assertEqual(p.box, Box(10, 100, 110, 200))
        self.assertEqual(pg.pdf_form, ["form:20"])
        self.assertEqual(pg.pdf_curve, ["curve:20"])

    def test_expansion_at_full_scale_precedes_shrink(self):
        p = paragraph()
        engine = Engine(
            lambda box, scale, mode: scale == 1.0 and (box.x2 > 110 or box.y < 100)
        )
        pg = page(
            [p],
            pdf_figure=[SimpleNamespace(box=Box(500, 100, 600, 200))],
            pdf_curve=[SimpleNamespace(box=Box(20, 80, 30, 90))],
        )
        with install(engine) as obj:
            scale, _ = obj._find_optimal_scale_and_layout(
                p, pg, [Unit(20)], apply_layout=True
            )
        self.assertEqual(scale, 1.0)
        self.assertEqual(engine.calls[1][:5], (10, 82, 110, 200, 1.0))

    def test_obstacle_limited_expansion_attempts_bottom_at_full_scale(self):
        # A right-side form prevents useful right expansion; the verified
        # bottom boundary is still attempted before shrinking.
        p = paragraph()
        pg = page([p], pdf_form=[SimpleNamespace(box=Box(111, 100, 120, 200))])
        engine = Engine(
            lambda box, scale, mode: scale == 1.0 and (box.x2 > 110 or box.y < 100)
        )
        with install(engine) as obj:
            scale, _ = obj._find_optimal_scale_and_layout(
                p, pg, [Unit(20)], apply_layout=True
            )
        self.assertEqual(scale, 1.0)
        self.assertEqual(p.box, Box(10, 2, 110, 200))
        self.assertEqual(engine.calls[1][:5], (10, 2, 110, 200, 1.0))

    def test_minimum_scale_is_attempted_and_content_restored_on_failure(self):
        p = paragraph()
        original = p.pdf_paragraph_composition
        pg = page()
        engine = Engine(lambda box, scale, mode: False)
        with install(engine, lp.LayoutPolicy(minimum_scale=0.5)) as obj:
            obj.retypeset_with_precomputed_scale(p, pg, [Unit(20)], 1.0)
        scales = [call[4] for call in engine.calls]
        self.assertAlmostEqual(scales[-1], 0.5)
        self.assertTrue(any(abs(scale - 0.6) < 1e-9 for scale in scales))
        self.assertEqual(p.pdf_paragraph_composition, ["source"])
        self.assertEqual(p.box, Box(10, 100, 110, 200))
        self.assertEqual(p.scale, 0.0)

    def test_render_paragraph_restores_content_after_native_failure(self):
        p = paragraph()
        original = p.pdf_paragraph_composition
        pg = page()
        engine = Engine(lambda box, scale, mode: False)
        with install(engine, lp.LayoutPolicy(expand_before_shrink=False)) as obj:
            obj.render_paragraph(p, pg, {})
        self.assertEqual(p.pdf_paragraph_composition, ["source"])
        self.assertEqual(engine.orders, [])

    def test_native_layout_exception_restores_original_state(self):
        p = paragraph()
        original = p.pdf_paragraph_composition
        engine = Engine()
        engine._layout_typesetting_units = lambda *args: (_ for _ in ()).throw(
            RuntimeError("bad glyph")
        )
        with install(engine) as obj:
            obj.retypeset_with_precomputed_scale(p, page(), [Unit(20)], 1.0)
        self.assertEqual(engine.calls, [])
        self.assertEqual(p.pdf_paragraph_composition, ["source"])
        self.assertEqual(p.box, Box(10, 100, 110, 200))
        self.assertEqual(p.scale, 0.0)

    def test_english_line_break_retry_is_bounded(self):
        engine = Engine(lambda box, scale, mode: False)
        with install(engine) as obj:
            obj._find_optimal_scale_and_layout(paragraph(), page(), [Unit(20)])
        modes = [call[5] for call in engine.calls]
        self.assertEqual(modes[:2], [True, True])
        self.assertEqual(modes[-2:], [False, False])
        self.assertEqual(modes.count(True), modes.count(False))

    def test_form_and_curve_block_right_and_bottom_expansion(self):
        p = paragraph()
        form = SimpleNamespace(box=Box(120, 100, 130, 110))
        curve = SimpleNamespace(box=Box(20, 80, 30, 90))
        pg = page([p], pdf_form=[form], pdf_curve=[curve])
        with install(Engine()) as obj:
            self.assertEqual(obj.get_max_right_space(p.box, pg), 120)
            self.assertEqual(obj.get_max_bottom_space(p.box, pg), 80)

    def test_generated_form_and_curve_do_not_block_later_paragraph(self):
        first = paragraph()
        second = paragraph(Box(10, 50, 110, 90))
        pg = page([first, second])
        engine = Engine(lambda box, scale, mode: box is first.box)
        with install(engine) as obj:
            obj.retypeset_with_precomputed_scale(first, pg, [Unit(20)], 1.0)
            # Native-generated objects share the source box but are owned by
            # the first paragraph and must not count as page-level obstacles.
            self.assertEqual(obj.get_max_bottom_space(second.box, pg), 0)
            self.assertEqual(obj.get_max_right_space(second.box, pg), 900)

    def test_disabled_harmonization_keeps_per_paragraph_scales(self):
        p1 = paragraph()
        p2 = paragraph(Box(10, 300, 200, 400))
        document = SimpleNamespace(page=[page([p1, p2])])
        engine = Engine(lambda box, scale, mode: box.x2 > 110 or scale <= 0.8)
        with install(engine, lp.LayoutPolicy(expand_before_shrink=False)) as obj:
            obj.preprocess_document(document, SimpleNamespace(advance=lambda: None))
        self.assertEqual(p1.optimal_scale, 0.8)
        self.assertEqual(p2.optimal_scale, 1.0)

    def test_enabled_harmonization_uses_native_mode_clamp(self):
        p1 = paragraph()
        p2 = paragraph(Box(10, 300, 200, 400))
        document = SimpleNamespace(page=[page([p1, p2])])
        engine = Engine(lambda box, scale, mode: box.x2 > 110 or scale <= 0.8)
        with install(
            engine,
            lp.LayoutPolicy(expand_before_shrink=False, harmonize_document_scale=True),
        ) as obj:
            obj.preprocess_document(document, SimpleNamespace(advance=lambda: None))
        self.assertAlmostEqual(p1.optimal_scale, 0.8)
        self.assertAlmostEqual(p2.optimal_scale, 0.8)

    def test_policy_validation_and_idempotent_policy_update(self):
        for value in (float("nan"), float("inf"), 0.49, 1.01, True, "0.6"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                lp.LayoutPolicy(minimum_scale=value)
        self.assertEqual(lp.LayoutPolicy(minimum_scale=0.5).minimum_scale, 0.5)
        self.assertEqual(lp.LayoutPolicy(minimum_scale=1).minimum_scale, 1)
        with (
            patch.object(lp, "_active_policy", None),
            patch.object(lp, "_installation", None),
        ):
            cls = type("FakeTypesetting", (Engine,), {})
            for name in lp._METHODS:
                setattr(cls, name, getattr(Engine(), name))
            il = SimpleNamespace(Box=Box, PdfParagraphComposition=Composition)
            with (
                patch.object(lp, "_native_typesetting", return_value=(cls, il)),
                patch.object(lp, "_verify_version"),
            ):
                first = lp.LayoutPolicy(minimum_scale=0.7)
                second = lp.LayoutPolicy(minimum_scale=0.9)
                lp.install_layout_policy(first)
                wrapped = cls._find_optimal_scale_and_layout
                lp.install_layout_policy(second)
                self.assertIs(cls._find_optimal_scale_and_layout, wrapped)
                self.assertIs(lp.active_policy(), second)


if __name__ == "__main__":
    unittest.main()
