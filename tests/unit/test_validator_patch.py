"""Regression tests for the paperlocale literal-list/CJK validator patch.

Run inside a patched paper-v5 job or API image:

    podman run --rm -v "$PWD/paper-v5/tests:/tests:ro" \
      --entrypoint /app/.venv/bin/python \
      localhost/paper-auto-v5-app:<image> /tests/test_validator_patch.py
"""

import unittest

try:
    from paperlocale import contracts
except ModuleNotFoundError as exc:  # Host python is not inside the app image.
    raise unittest.SkipTest(f"run inside the paper-v5 app image: {exc}") from exc


class LiteralListGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not hasattr(contracts, "_looks_like_literal_list_or_schema"):
            raise AssertionError("paperlocale validator patch is missing")

    def test_ordinary_english_prose_still_requires_chinese(self):
        source = (
            "We propose a new evaluation method that measures how well language "
            "models follow instructions across many realistic tasks, and we show "
            "that the proposed approach improves performance over strong baselines."
        )
        errors = contracts.validate_translation(source, source)
        self.assertIn("长正文片段缺少中文译文", errors)

    def test_chinese_translation_passes(self):
        source = (
            "We propose a new evaluation method that measures how well language "
            "models follow instructions across many realistic tasks."
        )
        target = "我们提出一种新的评估方法，用来衡量语言模型在许多真实任务中遵循指令的能力。"
        self.assertNotIn("长正文片段缺少中文译文", contracts.validate_translation(source, target))

    def test_literal_identifier_and_author_lists_are_exempt(self):
        cases = [
            "{jiarui_lu, tholleis, yizhe_zhang, baumayer f_nan, haoping_bai, shuang_ma2, sma7}",
            "Alice Smith, Bob Jones, Carol White, David Brown, Eve Black, Frank Green, Grace Hall",
            '"method": "sampling/createMessage", "params": { "messages": [',
            "function installCapScope(pi: ExtensionAPI, caps: Record<string, unknown>)",
            "SiliconFriend, ChatGLM, BELLE, ChatGPT, MemoryBank, LongTermMemory, EvaluationSuite",
        ]
        for source in cases:
            with self.subTest(source=source):
                self.assertTrue(contracts._looks_like_literal_list_or_schema(source))
                errors = contracts.validate_translation(source, source)
                self.assertNotIn("长正文片段缺少中文译文", errors)

    def test_scientific_marker_gate_is_not_weakened(self):
        source = (
            "As shown in Table {v0}, the model achieves a much higher score than "
            "the baseline across every benchmark, and this improvement is consistent."
        )
        target = "如表所示，该模型在所有基准上都取得了远高于基线的分数，而且这一提升非常稳定。"
        errors = contracts.validate_translation(source, target)
        self.assertTrue(any(error.startswith("formula 标记") for error in errors))


if __name__ == "__main__":
    unittest.main()
