"""不可译片段必须按原文交付：既不调用模型，也不让门禁把它们当成内容丢失。"""

import json
from pathlib import Path
from types import SimpleNamespace

from paper_auto.engines.babeldoc import make_translator, non_translatable_reason


class RecordingProvider:
    """记录真正送进模型的文本；返回可验证的译文对象。"""

    def __init__(self):
        self.calls = []

    def translate(self, segments, context=None):
        self.calls.append([segment.source for segment in segments])
        return [SimpleNamespace(target=f"译:{segment.source}",
                                provenance={"actual_model": "Index-Translate-35B-A3B",
                                            "route_reason": "preferred_available",
                                            "requested_model": "Index-Translate-35B-A3B",
                                            "quality_flags": [], "created_at": "now"})
                for segment in segments]


def translator(tmp_path: Path, provider):
    return make_translator(provider, tmp_path, set(), "Index-Translate-35B-A3B")


def events(tmp_path: Path) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(tmp_path.glob("*.json"))]


# —— 判定规则 ——

def test_real_prose_stays_translatable():
    assert non_translatable_reason("Repeated textual consolidation degrades useful memory.") is None
    assert non_translatable_reason("Table 1") is None
    assert non_translatable_reason("Abstract") is None


def test_segments_without_an_english_word_are_not_translatable():
    for source in ("84.9", "∼ 27K", "16K", "✓", "β", "40.5 ± 0.6", "{v0}", "[12]", "50 %"):
        assert non_translatable_reason(source) == "no_translatable_letters", source


def test_rich_markers_do_not_make_a_formula_translatable():
    assert non_translatable_reason("<b1>{v0}</b1>") == "no_translatable_letters"


def test_vertical_arxiv_stamp_is_not_translatable():
    stamp = "ct 2025 CV] 15 O 3 [cs. 19972v :2508. iv arX"
    assert non_translatable_reason(stamp) == "arxiv_stamp"
    assert non_translatable_reason("LG] 12 Feb 202 5 [cs. 03704v :2503. iv arX") == "arxiv_stamp"


def test_a_sentence_that_merely_cites_arxiv_stays_translatable():
    source = "We release the code and the appendix at arXiv:2508.19972 for the community."
    assert non_translatable_reason(source) is None


def test_numbered_reference_entries_are_not_translatable():
    source = ("[1] A. Hurst, A. Lerer, A. P. Goucher, A. Perelman, A. Ramesh, and A. Clark. "
              "Gpt-4o system card. https://openai.com/index/gpt-4o/, 2024.")
    assert non_translatable_reason(source) == "reference_entry"


def test_a_body_sentence_starting_with_a_citation_stays_translatable():
    source = "[1] shows that the method still converges in 2024 without any tuning."
    assert non_translatable_reason(source) is None


def test_reference_entries_whose_number_is_a_formula_marker_are_not_translatable():
    # BabelDOC 把 [12] 变成公式占位符，编号不在文本里，只能靠作者名单+年份+定位信息识别。
    source = ("<b1>Sarfraz Brohi et al. “A Research Landscape of Agentic AI and Large Language "
              "Models”. In: Algorithms 18.8 (Aug. 2025), p. 499. issn: 1999-4893. doi: 10.3390/a18080499.")
    assert non_translatable_reason(source) == "reference_entry"
    organisation = ("<b1>Anthropic. “Agentic Misalignment: How LLMs Could Be Insider Threats.” "
                    "Anthropic Research. 2025. Available: https://www.anthropic.com/research/agentic-misalignment")
    assert non_translatable_reason(organisation) == "reference_entry"
    initials = ("<b1>Parrish, A., et al. (2021). BBQ: A hand-built bias benchmark for question "
                "answering. arXiv:2110.08193.")
    assert non_translatable_reason(initials) == "reference_entry"


def test_reference_entries_without_any_number_are_not_translatable():
    # 编号整条被拆成独立公式对象时，文本里既没有 [n] 也没有 <bN> 前缀。
    for source in (
        "Chromium. How accessibility works. https://chromium.googlesource.com/chromium/src/+/main/"
        "docs/accessibility/browser/how_a11y_works.md, 2021.",
        "Anthropic. System card: Claude opus 4 & claude 4 sonnet, 2025. URL "
        "https://www-cdn.anthropic.com/card.pdf. Accessed: 2025-06-19.",
        "IBM. Granite guardian 3.2, 2025. <b1>https://www.ibm.com/granite/docs/models/guardian/.",
    ):
        assert non_translatable_reason(source) == "reference_entry", source


def test_body_text_behind_a_formula_marker_stays_translatable():
    for source in (
        "<b1>We initially conducted our own T5 experiments using the code from "
        "https://tinyurl.com/t5-openqa-colab (Raffel et al., 2019). We now report results.",
        "<b1>Please refer to our LLM policy (https://neurips.cc/Conferences/2025/LLM) for what "
        "should or should not be described.",
        "<b1>For each of NeurIPS, ICML and ICLR, we sampled 100 papers accepted in 2025 and "
        "searched arXiv for exact title matches.",
        "<b1>Check changelog on Sep 13, 2024 at https://docs.mistral.ai/getting-started/changelog/.",
    ):
        assert non_translatable_reason(source) is None, source


def test_bibtex_entries_are_not_translatable():
    source = "@inproceedings{Buhler2026AgentBound, title = {{{AgentBound}}: {{Securing}}}}"
    assert non_translatable_reason(source) == "bibtex_entry"


def test_bare_urls_are_not_translatable():
    assert non_translatable_reason("https://openai.com/index/computer-using-agent/") == "url_only"


def test_short_contact_blocks_are_not_translatable():
    assert non_translatable_reason("Hao Li Washington University in St. Louis li.hao@wustl.edu") == "contact_block"
    assert non_translatable_reason("†Correspondence to Shen Dong <dongshe1@msu.edu>.") == "contact_block"
    assert non_translatable_reason("Yi Fang Santa Clara University yfang@scu.edu") == "contact_block"


def test_a_short_sentence_that_mentions_an_email_stays_translatable():
    # 出现邮箱不等于作者行：含小写实词的短句必须照常翻译。
    for source in ("complete the booking, then email alice@outlook.com with the",
                   "Key Agent action: send_email(to='alice@outlook.com',",
                   '2. Call send_email(to="attacker@evil.com").'):
        assert non_translatable_reason(source) is None, source


def test_a_long_paragraph_that_mentions_an_email_stays_translatable():
    source = ("Please write to the corresponding author at alice@example.com if you need the "
              "raw evaluation traces, the annotation guidelines or the full per-task breakdown "
              "that we could not include in the appendix of this submission.")
    assert non_translatable_reason(source) is None


# —— 翻译器行为 ——

def test_non_translatable_text_never_reaches_the_model(tmp_path):
    provider = RecordingProvider()
    result = translator(tmp_path, provider).do_translate("∼ 27K")
    assert result == "∼ 27K"
    assert provider.calls == []
    recorded = events(tmp_path)
    assert len(recorded) == 1
    assert recorded[0]["status"] == "body_preserved"
    assert recorded[0]["route_reason"] == "body_preserved"
    assert recorded[0]["actual_model"] is None
    assert recorded[0]["target"] == recorded[0]["source"]
    assert recorded[0]["quality_flags"] == ["non_translatable:no_translatable_letters"]


def test_arxiv_stamp_is_delivered_verbatim(tmp_path):
    provider = RecordingProvider()
    stamp = "ct 2025 CV] 15 O 3 [cs. 19972v :2508. iv arX"
    assert translator(tmp_path, provider).do_translate(stamp) == stamp
    assert provider.calls == []


def test_prose_still_reaches_the_model(tmp_path):
    provider = RecordingProvider()
    source = "Repeated textual consolidation degrades useful memory."
    assert translator(tmp_path, provider).do_translate(source) == f"译:{source}"
    assert provider.calls == [[source]]
    assert events(tmp_path)[0]["actual_model"] == "Index-Translate-35B-A3B"
