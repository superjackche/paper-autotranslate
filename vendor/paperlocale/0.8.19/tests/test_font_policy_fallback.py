"""Verify real bundled font selection, including missing-glyph fallback."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "vendor/paperlocale/0.8.19/src"))

from paperlocale.font_policy import FontPolicy  # noqa: E402


class FontPolicyGlyphFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.assets = ROOT / "assets/fonts"
        cls.policy = FontPolicy(cls.assets)

    def test_bold_serif_cross_uses_bundled_fallback(self):
        style = {"serif": True, "bold": True}
        self.assertFalse(self.policy._target("NotoSerif-Bold.ttf").font.has_glyph(ord("✗")))
        # U+2713 is supported by the bundled fallback and must survive intact.
        self.assertEqual(self.policy.select(style, "✓").name, "LXGWWenKai-Regular.1.520.ttf")
        face = self.policy.select(style, "✗")
        self.assertEqual(face.name, "LXGWWenKai-Regular.1.520.ttf")
        self.assertTrue(face.font.has_glyph(ord("✗")))

    def test_supported_cjk_style_selection_is_unchanged(self):
        face = self.policy.select({"serif": True, "bold": True}, "中")
        self.assertEqual(face.name, "SourceHanSerifCN-Bold.ttf")
        self.assertTrue(face.font.has_glyph(ord("中")))

    def test_character_missing_from_all_bundled_fonts_fails(self):
        with self.assertRaisesRegex(ValueError, r"U\+10FFFF"):
            self.policy.select({"serif": True, "bold": True}, "\U0010ffff")


if __name__ == "__main__":
    unittest.main()
