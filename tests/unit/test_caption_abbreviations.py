"""TABLE/FIGURE captions must not turn every upper-case word into an acronym."""

from paperlocale.contracts import _ordinary_heading_words, validate_translation


def errors(source: str, target: str) -> list[str]:
    return validate_translation(source, target)


def test_table_caption_ordinary_words_are_not_abbreviations():
    source = "TABLE 1. PER-VECTOR RELEASED SUPPORTING WORKS IN THE CURRENT PUBLIC CORPUS."
    assert errors(source, "表1：当前公共语料库中按向量分类的已发布支持性作品。") == []


def test_table_caption_keeps_real_acronyms_protected():
    source = "TABLE 3. COMPARISON OF BERT AND GLUE BASELINES."
    assert errors(source, "表3：BERT 与 GLUE 基线对比。") == []
    assert errors(source, "表3：基线对比。") != []


def test_short_upper_case_tokens_stay_protected_in_captions():
    # BERT/GLUE/DIM/AVG are dictionary words, yet in a caption they are acronyms.
    assert "DIM" not in _ordinary_heading_words("TABLE 4. DIM REDUCTION RESULTS.")
    assert "AVG" not in _ordinary_heading_words("TABLE 5. AVG LATENCY RESULTS.")
    assert errors("TABLE 4. DIM REDUCTION RESULTS.", "表4：降维约简结果。") != []


def test_model_name_ending_in_an_english_word_stays_protected():
    assert "LLMSCOPE" not in _ordinary_heading_words("TABLE 2. OVERPRIVILEGE RATIO FOR LLMSCOPE")
    assert errors("TABLE 2. OVERPRIVILEGE RATIO FOR LLMSCOPE", "表2：越权比例") != []


def test_roman_numeral_in_a_caption_is_not_an_abbreviation():
    assert "II" in _ordinary_heading_words("TABLE II RESULTS OF THE STUDY.")
    assert "III" in _ordinary_heading_words("TABLE III ABLATION RESULTS ON WORKSPACE.")


def test_caption_function_words_are_released():
    exempt = _ordinary_heading_words("TABLE 1. WE REPORT THE NUMBER OF METHODS FOR EACH APPLICATION.")
    assert {"WE", "THE", "OF", "FOR", "EACH"} <= set(exempt)


def test_body_text_acronyms_are_untouched():
    assert errors("We evaluate BERT on the GLUE benchmark.",
                  "我们在 GLUE 基准上评估 BERT。") == []
    assert errors("We evaluate BERT on the GLUE benchmark.",
                  "我们在该基准上评估模型。") != []


def test_non_caption_heading_exemption_is_unchanged():
    # Plain headings keep the pre-existing rule: a heading whose every token is a
    # dictionary word is released wholesale, which is why captions needed their own
    # short-token guard instead of reusing this branch.
    assert set(_ordinary_heading_words("ABLATION STUDY")) == {"ABLATION", "STUDY"}
    assert set(_ordinary_heading_words("COMPARISON OF BERT BASELINES")) == {
        "COMPARISON", "OF", "BERT", "BASELINES"}
    assert "AGENTDOJO" not in _ordinary_heading_words("COMPARISON OF AGENTDOJO BASELINES")
