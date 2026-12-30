"""Regression tests for the paper-v5 runtime guard patches.

Run inside a patched paper-v5 job image:

    podman run --rm -v "$PWD/paper-v5/tests:/tests:ro" \
      --entrypoint /app/.venv/bin/python \
      localhost/paper-auto-v5-app:<job-image> /tests/test_runtime_guards.py
"""

import unittest

try:
    from paper_auto.engines.babeldoc import _ReferenceMatcher, _returned_unchanged_preserves_source
    from paper_auto.providers.stepfun import StepFunReviewer
    from paper_auto.quality import gate, scientific
    from paperlocale import contracts, quantities
    from paperlocale.pipeline import restored_content_errors
except ModuleNotFoundError as exc:  # Host python is not inside the app image.
    raise unittest.SkipTest(f"run inside the paper-v5 app image: {exc}") from exc


class RuntimeGuardsTest(unittest.TestCase):
    def test_standalone_units_ignore_apostrophes_dotted_abbreviations_and_percent_word(self):
        for value in ("I’m discussing the result", "at 7 a.m. today", "a few percent more"):
            with self.subTest(value=value):
                self.assertEqual(quantities.standalone_units(value), [])
        self.assertEqual(scientific.quantities("a few percent more"), [])
        self.assertEqual(
            [q.signature for q in quantities.find_quantities("over 90% effectiveness")],
            ["90 %"],
        )
        self.assertIn("m", [label for _, _, label in quantities.standalone_units("length in m")])

    def test_possessive_age_is_not_seconds(self):
        self.assertEqual(scientific.quantities("a man in his 30s with dark hair"), [])
        self.assertEqual(scientific.quantities("a delay of 30 s"), [("30", "s")])

    def test_model_size_suffix_glued_to_english_word_still_matches_quantity(self):
        report = scientific.check_scientific(
            "Elo scores for a 52B context-distilled model",
            "52Bcontext蒸馏模型的Elo分数",
        )
        self.assertEqual(report.errors, [])
        self.assertEqual(report.matched, report.expected)

    def test_affiliation_number_glued_to_place_name_is_not_a_billion_quantity(self):
        report = scientific.check_scientific(
            "1Beijing University of Posts and Telecommunications, China",
            "1北京邮电大学，中国",
        )
        self.assertEqual(report.errors, [])

    def test_template_variables_are_not_math_delimiters(self):
        source = "Store the text in variable ${v0} and call the function with ${v1}."
        target = "将该文本存入变量 ${v0}，并用 ${v1} 调用函数。"
        self.assertEqual(scientific.protected_formulas(source), [])
        self.assertEqual(scientific.check_scientific(source, target).errors, [])
        self.assertEqual(scientific.protected_formulas("$x+1$ and ${v0}"), ["$x+1$"])

    def test_inline_brace_placeholders_normalize_pdf_spacing_and_tuple_punctuation(self):
        source = "where Ys = {T s}, X t = {T t}, and pairs are {(xi, yi)}."
        target = "其中 Ys={Ts}，Xt={Tt}，并且数对为 {xiyi}。"
        self.assertEqual(scientific.check_scientific(source, target).errors, [])
        errors = scientific.check_scientific(
            "for {e ∈ G | tsk < tei < tsk+1}, store { ̃x1:n}.",
            "对 {e∈G|tsk<tei<tsk+1}，存储 { ˜x1:n}。",
        ).errors
        self.assertFalse([e for e in errors if e.startswith("placeholder_")], errors)
        errors = scientific.check_scientific("prompt {subject} is a", "提示{主题}是").errors
        self.assertIn("placeholder_missing:{subject}", errors)
        errors = scientific.check_scientific(
            "Dintrain = {v(cid:96)i ∈ Rdmodel}.", "Dintrain={vi∈Rdmodel}。"
        ).errors
        self.assertFalse([e for e in errors if e.startswith("placeholder_")], errors)

    def test_translated_pseudocode_braces_are_not_protected_placeholders(self):
        source = (
            "1: Ot1 ← concat(O1:t) {Consolidate tool outputs}\n"
            "13: return True {Attack detected}\n"
            "17: return False {No attack detected}"
        )
        target = (
            "1: Ot1←concat(O1:t){合并工具输出}\n"
            "13: 返回 True{检测到攻击}\n"
            "17: 返回 False{未检测到攻击}"
        )
        errors = scientific.check_scientific(source, target).errors
        self.assertFalse([e for e in errors if e.startswith("placeholder_")], errors)
        errors = scientific.check_scientific("{ci or cki}Bi=1", "{ci或cki}Bi=1").errors
        self.assertFalse([e for e in errors if e.startswith("placeholder_")], errors)

    def test_reference_matcher_handles_rich_markers_inside_punctuation_heavy_entry(self):
        references = (
            "References",
            "https://learnprompting.",
            "Sandwitch defense.",
            "org/docs/prompt_hacking/defensive_",
            "measures/sandwich_defense, 2023.",
        )
        matcher = _ReferenceMatcher(references)
        translated = (
            "Sandwitch defense. https://learnprompting. org/docs/prompt<b1>hacking/"
            "defensive<b2>measures/sandwich<b3>defense, 2023."
        )
        self.assertTrue(matcher.matches(translated))
        body = (
            "<b1>We propose a completely different evaluation method for long-horizon "
            "language-model agents and report consistent gains.</b1>"
        )
        self.assertFalse(matcher.matches(body))

    def test_vector_gate_accepts_rounding_boundary_collision_with_preserved_drawing_ops(self):
        before = {"drawings": 581, "drawing_ops": 10177}
        after = {"drawings": 579, "drawing_ops": 10177}
        self.assertTrue(gate._vectors_preserved(before, after))
        self.assertFalse(gate._vectors_preserved(
            before, {"drawings": 579, "drawing_ops": 10175}
        ))
        self.assertTrue(gate._vectors_preserved(
            {"drawings": 10}, {"drawings": 10}
        ))

    def test_image_gate_ignores_gradient_shading_pseudo_images(self):
        class FakePage:
            def get_bboxlog(self):
                return [
                    ("fill-text", None),
                    ("fill-image", None),
                    ("fill-imgmask", None),
                    ("fill-shade", None),
                    ("fill-shade", None),
                    ("fill-path", None),
                ]

        self.assertEqual(gate._image_paint_count(FakePage()), 2)

    def test_returned_unchanged_with_retained_formulas_restores_source_text(self):
        source = "f = 1 − cos(,!,,!) and the template {subject} is a"
        # Capture reconstruction can drop formula-internal punctuation/spaces.
        target = "f=1−cos(,!,!)and the template{subject}is a"
        row = {
            "unicode": source,
            "translation_outcome": {
                "Passthrough": {
                    "reason": "ReturnedUnchanged",
                    "formulas": [[10, {"Retained": {"occurrences": 1}}]],
                }
            },
        }
        self.assertTrue(_returned_unchanged_preserves_source(row, source, target))
        changed = {**row, "translation_outcome": {"Passthrough": {
            "reason": "ReturnedUnchanged",
            "formulas": [[10, {"Changed": {"occurrences": 1}}]],
        }}}
        self.assertFalse(_returned_unchanged_preserves_source(changed, source, target))
        mismatched = {**row, "unicode": "different source"}
        self.assertFalse(_returned_unchanged_preserves_source(mismatched, source, target))
        no_formulas = {**row, "translation_outcome": {"Passthrough": {
            "reason": "ReturnedUnchanged", "formulas": [],
        }}}
        self.assertFalse(_returned_unchanged_preserves_source(no_formulas, source, target))
        # Exact non-whitespace NFKC equality keeps the older safe path.
        nfkc_row = {"unicode": "a b", "translation_outcome": {}}
        self.assertTrue(_returned_unchanged_preserves_source(
            nfkc_row, "a b", "ab"
        ))

    def test_review_bracket_normalization_does_not_stop_at_decimal_point(self):
        source = "Accuracy (42.86% on Type {v0}, and (49.04% on Type {v1} Control)."
        target = "准确率（在类型 {v0} 上为 42.86%），以及（在类型 {v1} 对照组为 49.04%）。"
        anchors = {"{v0}": "I)", "{v1}": "II"}

        def validator(candidate):
            return contracts.validate_translation(
                source, candidate, None, anchor_text=anchors
            ) + restored_content_errors(source, candidate, anchors)

        errors = validator(target)
        self.assertEqual(len(errors), 1, errors)
        self.assertTrue(errors[0].startswith("restored_content 还原固定锚点后括号不配对："))
        normalized, evidence = StepFunReviewer._normalize_anchor_brackets(
            target, errors, validator, source, anchors
        )
        self.assertIsNotNone(normalized)
        self.assertEqual(
            normalized,
            "准确率（在类型 {v0} 上为 42.86%，以及（在类型 {v1} 对照组为 49.04%）。",
        )
        self.assertEqual(validator(normalized), [])
        self.assertEqual(evidence["operation"], "remove_anchor_supplied_closer")


if __name__ == "__main__":
    unittest.main()
