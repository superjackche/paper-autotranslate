"""Per-paragraph fit policy for the version-pinned BabelDOC 0.6.4 engine.

Native line breaking, unit rendering and render-order handling remain in the
engine. A failed fit restores the paragraph before the native renderer can
leave it with an empty composition.
"""

from __future__ import annotations

import copy
import importlib.metadata
import logging
import math
import statistics
from dataclasses import dataclass

logger = logging.getLogger(__name__)
SUPPORTED_VERSION = "0.6.4"
_METHODS = (
    "preprocess_document",
    "_find_optimal_scale_and_layout",
    "render_paragraph",
    "get_max_right_space",
    "get_max_bottom_space",
)


@dataclass(frozen=True)
class LayoutPolicy:
    minimum_scale: float = 0.6
    expand_before_shrink: bool = True
    harmonize_document_scale: bool = False

    def __post_init__(self):
        scale = self.minimum_scale
        if (
            isinstance(scale, bool)
            or not isinstance(scale, (int, float))
            or not math.isfinite(scale)
            or not 0.5 <= scale <= 1.0
        ):
            raise ValueError("minimum_scale must be a finite number in [0.5, 1.0]")


_active_policy: LayoutPolicy | None = None
_installation = None


def active_policy() -> LayoutPolicy | None:
    """Return the installed policy, or None before installation."""
    return _active_policy


def _native_typesetting():
    try:
        from babeldoc.format.pdf.document_il import il_version_1 as il
        from babeldoc.format.pdf.document_il.midend.typesetting import Typesetting
    except ImportError as exc:
        raise RuntimeError("layout policy requires the BabelDOC engine") from exc
    return Typesetting, il


def _verify_version() -> None:
    try:
        version = importlib.metadata.version("babeldoc")
    except importlib.metadata.PackageNotFoundError:
        try:
            import babeldoc
        except ImportError as exc:
            raise RuntimeError("layout policy requires the BabelDOC engine") from exc
        version = getattr(babeldoc, "__version__", None)
    if version != SUPPORTED_VERSION:
        raise RuntimeError(
            f"layout policy supports BabelDOC {SUPPORTED_VERSION}, found {version}"
        )


def install_layout_policy(policy: LayoutPolicy) -> None:
    """Install once; later calls only update the policy (no stacked wrappers)."""
    global _active_policy, _installation
    if not isinstance(policy, LayoutPolicy):
        raise TypeError("policy must be a LayoutPolicy")
    cls, il = _native_typesetting()
    _verify_version()
    if _installation is not None and _installation[0] is cls:
        _active_policy = policy
        return
    native = {name: getattr(cls, name) for name in _METHODS}
    replacements = _make_replacements(native, il)
    for name, replacement in replacements.items():
        setattr(cls, name, replacement)
    _installation = (cls, native, il)
    _active_policy = policy


def _fit_scales(policy: LayoutPolicy, initial_scale: float):
    """Use native 0.05 steps to 0.6, then 0.1 steps, including the floor."""
    scale = min(max(initial_scale, policy.minimum_scale), 1.0)
    while True:
        yield scale
        if scale <= policy.minimum_scale:
            return
        step = 0.05 if scale > 0.6 else 0.1
        scale = max(policy.minimum_scale, round(scale - step, 10))


def _same_box(left, right) -> bool:
    return left is right or left == right


def _make_replacements(native, il):
    """Bind native snapshots and geometry types without importing at module load."""

    def preprocess_document(self, document, pbar):
        policy = _active_policy or LayoutPolicy()
        all_scales = []
        all_paragraphs = []
        for page in document.page:
            pbar.advance()
            # Native font-map setup, including nested XObject font maps.
            fonts = {f.font_id: f for f in page.pdf_font if f.font_id}
            page_fonts = {f.font_id: f for f in page.pdf_font if f.font_id}
            for key, value in self.font_mapper.fontid2font.items():
                fonts[key] = value
            for xobj in page.pdf_xobject:
                if xobj.xobj_id is not None:
                    fonts[xobj.xobj_id] = page_fonts.copy()
                    for font in xobj.pdf_font:
                        if (
                            xobj.xobj_id in fonts
                            and isinstance(fonts[xobj.xobj_id], dict)
                            and font.font_id
                        ):
                            fonts[xobj.xobj_id][font.font_id] = font
            for paragraph in page.pdf_paragraph:
                all_paragraphs.append(paragraph)
                unit_count = 0
                try:
                    units = self.create_typesetting_units(paragraph, fonts)
                    unit_count = len(units)
                    for unit in units:
                        if unit.formular:
                            unit_count += len(unit.formular.pdf_character) - 1
                    if all(unit.can_passthrough for unit in units):
                        paragraph.optimal_scale = 1.0
                    else:
                        paragraph.optimal_scale, _ = (
                            self._find_optimal_scale_and_layout(
                                paragraph, page, units, 1.0, True, False
                            )
                        )
                except Exception as exc:
                    logger.warning("预处理段落时出错：%s", exc)
                    paragraph.optimal_scale = 1.0
                if paragraph.optimal_scale is not None and paragraph.optimal_scale > 0:
                    all_scales.extend([paragraph.optimal_scale] * unit_count)
        if not all_scales:
            logger.error(
                "document_scales is empty, there seems no paragraph in this PDF"
            )
            return
        if not policy.harmonize_document_scale:
            return
        try:
            mode_scale = min(statistics.multimode(all_scales))
        except statistics.StatisticsError:
            mode_scale = statistics.median(all_scales)
        for paragraph in all_paragraphs:
            if (
                paragraph.optimal_scale is not None
                and paragraph.optimal_scale > mode_scale
            ):
                paragraph.optimal_scale = mode_scale

    def find_optimal_scale_and_layout(
        self,
        paragraph,
        page,
        typesetting_units,
        initial_scale=1.0,
        use_english_line_break=True,
        apply_layout=False,
    ):
        policy = _active_policy or LayoutPolicy()
        original_box = paragraph.box
        original_composition = paragraph.pdf_paragraph_composition
        if original_box is None:
            return initial_scale, None
        line_skip = 1.50 if self.is_cjk else 1.3
        final_units = None

        # Keep the native English-line-break retry without recursive wrapping.
        modes = (True, False) if use_english_line_break else (False,)
        for mode in modes:
            boxes = [original_box]
            if policy.expand_before_shrink:
                right = self.get_max_right_space(original_box, page) - 5
                bottom = self.get_max_bottom_space(original_box, page) + 2
                if bottom < original_box.y:
                    boxes.append(
                        il.Box(
                            x=original_box.x,
                            y=bottom,
                            x2=original_box.x2,
                            y2=original_box.y2,
                        )
                    )
                if right > original_box.x2:
                    boxes.append(
                        il.Box(
                            x=original_box.x,
                            y=original_box.y,
                            x2=right,
                            y2=original_box.y2,
                        )
                    )

            for scale in _fit_scales(policy, initial_scale):
                for box in boxes:
                    try:
                        units, fits = self._layout_typesetting_units(
                            typesetting_units,
                            box,
                            scale,
                            line_skip,
                            paragraph,
                            mode,
                        )
                    except Exception:
                        continue
                    if not fits:
                        continue
                    # Native fitting deep-copies its working box. Keep the
                    # paragraph box equal to the source/expanded fit box.
                    final_units = units
                    if apply_layout:
                        paragraph.scale = scale
                        paragraph.box = box
                        paragraph.pdf_paragraph_composition = []
                        for unit in units:
                            chars, curves, forms = unit.render()
                            for char in chars:
                                paragraph.pdf_paragraph_composition.append(
                                    il.PdfParagraphComposition(pdf_character=char)
                                )
                            page.pdf_curve.extend(curves)
                            page.pdf_form.extend(forms)
                    return scale, units

        # Signal failure so render_paragraph restores the pre-translation
        # source glyphs instead of accepting the translated input composition.
        paragraph.scale = 0.0
        return 0.0, None

    def restore_original(self, paragraph, original_box, original_composition):
        originals = getattr(self.translation_config, "_zotero_original_paragraphs", {})
        original = originals.get(id(paragraph))
        if original is not None and original[2] is not None:
            from babeldoc.format.pdf.document_il import (
                PdfFormula,
                PdfParagraphComposition,
            )

            chars, text, box = original
            paragraph.box = box
            paragraph.unicode = text
            paragraph.pdf_paragraph_composition = [
                PdfParagraphComposition(
                    pdf_formula=PdfFormula(box=copy.deepcopy(box), pdf_character=chars)
                )
            ]
        else:
            paragraph.box = original_box
            paragraph.pdf_paragraph_composition = original_composition
        paragraph.scale = 1.0
        paragraph.optimal_scale = 1.0
        logger.warning(
            "Restored source glyphs for an untranslated/unrenderable paragraph"
        )

    def render_paragraph(self, paragraph, page, fonts):
        original_box = paragraph.box
        original_composition = paragraph.pdf_paragraph_composition
        try:
            units = self.create_typesetting_units(paragraph, fonts)
            if not units:
                restore_original(self, paragraph, original_box, original_composition)
                return
            if all(unit.can_passthrough for unit in units):
                paragraph.scale = 1.0
                paragraph.pdf_paragraph_composition = (
                    self.create_passthrough_composition(units)
                )
                if not paragraph.pdf_paragraph_composition:
                    restore_original(
                        self, paragraph, original_box, original_composition
                    )
                return
            precomputed_scale = (
                paragraph.optimal_scale if paragraph.optimal_scale is not None else 1.0
            )
            if precomputed_scale <= 0:
                restore_original(self, paragraph, original_box, original_composition)
                return
            paragraph.pdf_paragraph_composition = []
            self.retypeset_with_precomputed_scale(
                paragraph, page, units, precomputed_scale
            )
        except Exception as exc:
            logger.warning("Paragraph layout failed; restoring source glyphs: %s", exc)
            restore_original(self, paragraph, original_box, original_composition)
            return
        if not paragraph.pdf_paragraph_composition or not paragraph.scale:
            restore_original(self, paragraph, original_box, original_composition)
            return
        self._update_paragraph_render_order(paragraph)

    def obstacle_limits(current_box, page):
        right = page.cropbox.box.x2 * 0.9
        bottom = page.cropbox.box.y * 1.1
        obstacles = (
            *getattr(page, "pdf_paragraph", ()),
            *getattr(page, "pdf_character", ()),
            *getattr(page, "pdf_figure", ()),
            *getattr(page, "pdf_form", ()),
            *getattr(page, "pdf_curve", ()),
        )
        for item in obstacles:
            box = getattr(item, "box", None)
            if box is None or _same_box(box, current_box):
                continue
            if (
                box.x2 > current_box.x2
                and box.x < right
                and not (box.y >= current_box.y2 or box.y2 <= current_box.y)
            ):
                right = min(right, box.x2 if box.x <= current_box.x else box.x)
            if (
                box.y < current_box.y
                and box.y2 > bottom
                and not (box.x >= current_box.x2 or box.x2 <= current_box.x)
            ):
                bottom = max(bottom, box.y2 if box.y2 >= current_box.y else box.y)
        return right, bottom

    def get_max_right_space(self, current_box, page):
        return obstacle_limits(current_box, page)[0]

    def get_max_bottom_space(self, current_box, page):
        return obstacle_limits(current_box, page)[1]

    return {
        "preprocess_document": preprocess_document,
        "_find_optimal_scale_and_layout": find_optimal_scale_and_layout,
        "render_paragraph": render_paragraph,
        "get_max_right_space": get_max_right_space,
        "get_max_bottom_space": get_max_bottom_space,
    }
