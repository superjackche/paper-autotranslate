"""翻译片段的稳定身份与科学信息完整性门禁。

PDF 版面引擎通常把公式和富文本替换为占位符后交给翻译器。如果模型删除
占位符而流水线继续渲染，最终 PDF 会直接缺公式。本模块把这类风险提升为
硬错误，并同时保护数字、单位、缩写、URL、DOI 和领域术语。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from unicodedata import normalize

from .caption_labels import caption_body, caption_label_errors, source_caption_label
from .domains import DomainPack, GlossaryEntry
from .quantities import (Quantity, dotted_kelvin_initials, figure_references, find_quantities,
                         hide_spans, standalone_units, unit_label)

FORMULA_RE = re.compile(r"\{v\d+\}")
STYLE_RE = re.compile(r"<style\s+id=['\"]\d+['\"]>|</style>", re.IGNORECASE)
# 模型可能保留了合法的 {v8}，又在普通指代处写出 {v8_PLACEHOLDER}。
# 只拦截带有明确内部后缀的花括号词元，不把 {v8_i} 等数学记号视为占位符。
_PLACEHOLDER_ALIAS_RE = re.compile(r"\{\s*v\s*[0-9]+\s*_\s*placeholder\s*\}", re.IGNORECASE)


def unexpected_placeholder_aliases(source: str, target: str) -> list[str]:
    """返回译文新增的伪造标记，保留原文以示例形式印出的相同字面量。"""
    def count(text):
        return Counter(re.sub(r"\s+", "", token).casefold()
                       for token in _PLACEHOLDER_ALIAS_RE.findall(normalize("NFKC", text)))

    return list((count(target) - count(source)).elements())


# 中文译文常把“获取”“下载”等词直接接在 URL 或 DOI 后。汉字必须作为
# 标识符边界，否则完整保留的网址会因中文后缀而被误判为篡改。
URL_RE = re.compile(
    r"https?://[^\s)\]}>,;，。；：！？）】》\u3400-\u9fff]+", re.IGNORECASE
)
DOI_RE = re.compile(
    r"\b10\.\d{4,9}/[^\s)\]}>,;，。；：！？）】》\u3400-\u9fff]+", re.IGNORECASE
)
# PDF 文本层常把引文号和产品版本紧贴在英文名后，如
# ``productivity3,17,18`` 和 ``NDVI3g``。第二个零宽分支允许数字紧跟
# ASCII 字母；正负号仍只能由第一分支接管，因此 ``mid-1960s``
# 中的连字符不会被误判为负号。
NUMBER_RE = re.compile(
    r"(?:(?<![\dA-Za-z])[-+−]?|(?<=[A-Za-z]))"
    r"\d+(?:[.,]\d+)?(?:[eE][-+]?\d+)?"
)
ABBREVIATION_RE = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z][A-Z0-9-]{1,})(?![A-Za-z0-9])")
# 论文小节常把编号后的整行排成小型大写。只在这种完整标题里还原普通
# 词的大小写，且 ON、AIR 只在能证明词义的搭配里处理。CRU、MTE、
# CERES-EBAF 等没有被识别为普通词的名称仍受既有缩写门禁约束。
_NUMBERED_UPPERCASE_HEADING = re.compile(r"\s*[0-9]{1,2}\)\s+[A-Z][A-Z0-9 \t\r\n&/(),.:–—-]*")
_NUMBERED_HEADING_WORDS = re.compile(
    r"(?<![A-Z0-9_-])(?:FEEDBACK\s+ON(?=\s+AIR\s+TEMPERATURE)|AIR\s+TEMPERATURE"
    r"|ENERGY\s+BUDGET(?:\s+TERMS)?|LATENT\s+HEATING|DATASET|FEEDBACK|GRIDDED|PROCESSING|TEMPERATURE)"
    r"(?![A-Z0-9_-])"
)
# 多段下划线字段是可直接用于数据查询的标识符，必须保留完整词元和次数。
DATA_FIELD_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z][A-Z0-9]*){3,}(?![A-Za-z0-9_])")
# 真实论文常把章节名、出版元数据和图件标签排成全大写。它们是应翻译的
# 普通英语词，而不是必须逐字保留的变量缩写。这里只列入批量运行中已经
# 观察到的明确类别；NDVI、MOE、DH、CO 等科学标记仍继续走硬门禁。
TRANSLATABLE_UPPERCASE_WORDS = frozenset(
    {
        "ABSTRACT",
        "ACCEPTED",
        "ACCESS",
        "ACKNOWLEDGMENTS",
        "AND",
        "APR",
        "APRIL",
        "ARTICLE",
        "AUG",
        "AUGUST",
        "AUTHOR",
        "AVAILABILITY",
        "BACKGROUND",
        "BY",
        "CITATION",
        "CONFLICT",
        "CONNECTING",
        "CONCLUSION",
        "CONCLUSIONS",
        "CONTRIBUTIONS",
        "COPULA-BASED",
        "COPYRIGHT",
        "CORRESPONDENCE",
        "DATA",
        "DEC",
        "DECEMBER",
        "DISCUSSION",
        "DISTRIBUTION",
        "DOWNWARD",
        "EDITED",
        "ELEVATION",
        "ESTABLISHING",
        "EXTREMES",
        "FEB",
        "FEBRUARY",
        "FIGURE",
        "FOR",
        "FUNDING",
        "INFORMATION",
        "INTEREST",
        "INTRODUCTION",
        "JAN",
        "JANUARY",
        "JUL",
        "JULY",
        "JUN",
        "JUNE",
        "KEYWORDS",
        "LETTER",
        "MAR",
        "MARCH",
        "MATERIAL",
        "MATERIALS",
        "MAY",
        "METHODS",
        "MODELLED",
        "NOV",
        "NOVEMBER",
        "OCT",
        "OCTOBER",
        "OF",
        "OPEN",
        "OPERATIONAL",
        "ORIGINAL",
        "PATTERNS",
        "PERMISSIONS",
        "PRECIPITATION",
        "PUBLICATION",
        "PUBLISHED",
        "RADIATION",
        "RECEIVED",
        "REFERENCES",
        "RESEARCH",
        "RESULTS",
        "REVISED",
        "REVIEWED",
        "SCIENCE",
        "SEP",
        "SEPT",
        "SEPTEMBER",
        "SILOS",
        "SIMULATION",
        "SOILS",
        "SPECIFICATIONS",
        "SPATIO-TEMPORAL",
        "STATEMENT",
        "STATEMENTS",
        "SUPPLEMENTARY",
        "SUPPORTING",
        "THE",
        "TOOLS",
        "TYPE",
        "TYPES",
        "VALIDATION",
        "VEGETATION",
        "VOL",
    }
)
# 国家缩写在机构地址和普通正文中可自然译为中文国名；继续要求保留其英文
# 表面形式会把正确的“美国”“英国”误判为信息丢失。
GEOGRAPHIC_ABBREVIATION_EXCLUSIONS = frozenset({"US", "USA", "UK"})
ADDRESS_REGION_RE = re.compile(r"\b([A-Z]{2})(?=,\s*USA\b)")
UNIT_RE = re.compile(
    # 边界拒绝与任意非中日韩文字母粘连，避免把 Météorologiques 的 M
    # 识别成 metre；同时允许中文译文直接写成“10 mm降水”。单位大小写
    # 具有科学含义，因此不能再对整条正则使用 IGNORECASE。
    r"(?<![^\W\d_\u3400-\u9fff])(?:%|°[CF]?|mm|cm|m|km|Pa|hPa|K|W\s*m-?2|"
    r"g\s*C\s*m-?2(?:\s*d-?1)?|µmol\s*m-?2\s*s-?1)(?![^\W\d_\u3400-\u9fff])",
)
CJK_RE = re.compile(r"[\u3400-\u9fff]")
ENGLISH_RE = re.compile(r"[A-Za-z]")
_MIXED_PROSE_WORD = re.compile(r"(?<=[\u3400-\u9fff])[^\S\r\n]*([a-z]{3,})[^\S\r\n]*(?=[\u3400-\u9fff])")


def _looks_like_literal_list_or_schema(text: str) -> bool:
    """高精度识别应保持原文的标识符/专名列表与 JSON/代码片段（不要求中文字符）。"""
    if not text:
        return False
    cleaned = FORMULA_RE.sub(" ", text).strip()
    if len(cleaned) < 20 or CJK_RE.search(cleaned):
        return False
    words = re.findall(r"[A-Za-z]{2,}", cleaned)
    if not words:
        return False
    prose_text = re.sub(r'"[^"\n]{0,500}"', " ", cleaned)
    stopwords = re.compile(
        r"\b(?:the|this|that|these|those|which|where|when|while|however|therefore|"
        r"moreover|furthermore|because|although|between|through|during|within|without|"
        r"results|figure|table|section|paper|model|models|method|methods|approach|shows|"
        r"show|demonstrate|propose|evaluate|experiment|experiments|performance|dataset|"
        r"training|learning|using|based|their|our|we|are|was|were|have|has|had|can|could|"
        r"should|would|may|might|also|from|into|with|such|only|both|each|other|more|most|"
        r"than|then|over|under|about|after|before)\b", re.I,
    ).findall(prose_text)
    if len(stopwords) / len(words) >= 0.10:
        return False
    quoted_keys = len(re.findall(r"""["'][A-Za-z_][A-Za-z0-9_-]*["']\s*:""", cleaned))
    if quoted_keys >= 1 and ("{" in cleaned or "}" in cleaned):
        return True
    markers = len(re.findall(r"\{v\d+\}", text))
    capitalized = sum(1 for word in words if word[0].isupper())
    capitalization = capitalized / len(words)
    if markers >= 2 and capitalization >= 0.5:
        return True
    if len(words) >= 8 and capitalization >= 0.85:
        return True
    if len(words) >= 4 and capitalization >= 0.85 and ("," in cleaned or ";" in cleaned):
        return True
    if (re.search(r"\b(?:import|from|def|class|function|const|let|var|return|print)\b", cleaned)
            and re.search(r"[(){}=\[\];]", cleaned)):
        return True
    prose_runs = re.compile(
        r"(?:\b[A-Za-z]{2,}\b(?:\s+|,\s+)){6,}\b[A-Za-z]{2,}\b"
    ).findall(prose_text)
    if sum(len(re.findall(r"[A-Za-z]{2,}", run)) for run in prose_runs) >= 10:
        return False
    camel = len(re.findall(r"\b[a-z]+[A-Z][A-Za-z0-9_]*\b", cleaned))
    snake = len(re.findall(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b", cleaned))
    if camel + snake >= 1 and ("," in cleaned or ";" in cleaned or "/" in cleaned
                               or "\\" in cleaned or cleaned.startswith(("{", "[", "("))):
        return True
    if (len(words) <= 24 and capitalization >= 0.5
            and re.search(r"[;(){}\[\]]", cleaned)):
        return True
    return False
TRAILING_PUNCTUATION = ".,;:!?。，、；：！？"


def normalize_text(text: str) -> str:
    """统一换行和外围空白，避免平台差异改变片段身份。"""

    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def segment_id(text: str) -> str:
    """用规范化原文生成稳定 SHA-256；相同片段可安全命中断点译文。"""

    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def _clean_identifiers(values: list[str]) -> Counter[str]:
    """去除 URL/DOI 末尾普通句末标点，允许中英文句号自然替换。"""

    return Counter(value.rstrip(TRAILING_PUNCTUATION) for value in values)


@lru_cache(maxsize=1)
def _english_heading_words() -> frozenset[str]:
    """离线 SCOWL 词表；缺词不视为缩写，只保留原有硬门禁。"""
    return frozenset(
        line.strip().casefold()
        for line in (Path(__file__).parent / "data" / "english-words.txt")
        .read_text(encoding="utf-8").splitlines()
    )


_HEADING_PREFIX_RE = re.compile(
    r"^\s*(?P<heading>(?:(?:[A-Z][A-Z0-9'’]*(?:[-‐‑‒–—―][A-Z0-9'’]+)*|[IVXLCDM]+|\d+|\{v\d+\})"
    r"(?:[\s.,:;()\[\]{}]+|$))+)"
)
_HYPHEN_RE = re.compile(r"[-‐‑‒–—―]")


@lru_cache(maxsize=1)
def _english_word_suffixes() -> frozenset[str]:
    return frozenset(word for word in _english_heading_words() if len(word) >= 4)


_VALID_ROMAN_RE = re.compile(
    r"X{0,3}(?:IX|IV|V?I{0,3})")

# 题注里的短全大写词优先按缩写处理：BERT、GLUE、DIM、MIX、AVG、CU 都是
# 词典里的普通词，但在这类位置它们几乎总是缩写。只有闭合的功能词表可以
# 放行短词，长词仍按词典判断。
_CAPTION_FUNCTION_WORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "both", "by", "each", "for", "from",
    "in", "into", "is", "it", "its", "not", "of", "on", "or", "our", "over", "that",
    "the", "their", "these", "this", "those", "to", "us", "was", "we", "were", "with",
})


def _is_roman_label(value: str) -> bool:
    """``MIX`` and ``DIM`` are acronyms, not numerals; only real numerals pass."""
    return bool(value) and _VALID_ROMAN_RE.fullmatch(value) is not None


def _ordinary_heading_words(text: str) -> list[str]:
    """只放行标题中的普通英语词，不推断正文中的缩写。"""
    # ``FIGURE 2.`` / ``TABLE II`` 只是结构标签；标签之后的整段大写题注
    # 仍须按普通英语词判断，否则题注里的每个词都会被当成缩写。
    labels: list[str] = []
    structural_label = re.match(r'^\s*(FIGURE|TABLE)\s+(?:S?\d+|[IVXLCDM]+)\b', text, re.I)
    if structural_label:
        labels.append(structural_label[1].upper())
    caption = bool(structural_label)
    index_heading = re.match(r"\s*(INDEX\s+TERMS|KEYWORDS?)\b", text, re.I)
    if index_heading:
        return labels + re.findall(r"[A-Z]+", index_heading[1].upper())
    text = FORMULA_RE.sub(" ", text)
    if re.fullmatch(r"\s*[A-Z]{2}\s*", text):
        return labels
    # ``str.isupper`` is also true for Chinese prose containing acronyms.
    # Only English headings may use the dictionary-word exemption.
    if re.search(r"[\u3400-\u9fff]", text):
        return labels
    if text.isupper():
        heading = text
    else:
        match = _HEADING_PREFIX_RE.match(text)
        if match is None:
            return labels
        heading = match["heading"]
    dictionary = _english_heading_words()
    roman_labels = {match.group() for match in _ROMAN_NUMERAL_RE.finditer(heading)}
    heading_tokens = re.findall(r"[A-Z][A-Z0-9'’]*(?:[-‐‑‒–—―][A-Z0-9'’]+)*", heading)

    def ordinary(value: str) -> bool:
        lowered = value.casefold()
        parts = [part for part in _HYPHEN_RE.split(lowered) if part]
        if caption:
            if _is_roman_label(value):
                return True
            if len(value) <= 4 and lowered not in _CAPTION_FUNCTION_WORDS:
                return False
            # 题注不用后缀规则：LLMSCOPE、AGENTSCOPE 这类拼接模型名会以
            # scope 结尾而被误判成普通词。
            return (lowered in dictionary
                    or (lowered.endswith("ibility") and lowered[:-5] + "le" in dictionary)
                    or all(part in dictionary and (len(part) > 2 or len(value) > 3)
                           for part in parts))
        return (lowered in dictionary
                or (lowered.endswith("ibility") and lowered[:-5] + "le" in dictionary)
                or (value in roman_labels and _is_roman_label(value))
                or all(part in dictionary and (len(part) > 2 or len(value) > 3) for part in parts)
                or any(len(part) >= 4 and lowered.endswith(part) and len(lowered) > len(part)
                       for part in _english_word_suffixes()))

    if heading_tokens and any(len(value) > 2 for value in heading_tokens) and all(
        (ordinary(value) if caption else
         (value in roman_labels and _is_roman_label(value))
         or value.casefold() in dictionary
         or (value.casefold().endswith("ibility") and value.casefold()[:-5] + "le" in dictionary)
         or all(part in dictionary or len(part) == 1 for part in _HYPHEN_RE.split(value.casefold()))
         or any(len(part) >= 4 and value.casefold().endswith(part) and len(value.casefold()) > len(part)
                for part in _english_word_suffixes()))
        for value in heading_tokens
    ):
        exempt = [value for value in heading_tokens
                  if len(value) > 2 or (value in roman_labels and _is_roman_label(value))
                  or value.casefold() in {"of", "in", "on", "to", "by", "at", "for", "and", "or", "as"}]
        if caption:
            # 题注已由 ``ordinary`` 判定，短功能词（WE、OUR、EACH…）不再被
            # 旧的长度过滤误留成必须保留的缩写。
            return labels + [value for value in heading_tokens if ordinary(value)]
        return labels + exempt
    candidates = ABBREVIATION_RE.findall(heading)
    if not any(len(value) > 2 for value in candidates):
        return labels
    words = [value for value in candidates if ordinary(value)]
    return labels + words


_CHINESE_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6,
    "柒": 7, "捌": 8, "玖": 9,
}
_CHINESE_COMPACT_UNITS = {"亿": 10**8, "万": 10**4}
_ROMAN_NUMERAL_RE = re.compile(r"(?<![A-Za-z0-9])[IVXLCDM]+(?![A-Za-z0-9])")
_ZH_NUMBER = re.compile(
    r"(?<![0-9零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖])"
    r"(?P<value>[0-9]+|[零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖]+)"
    r"(?P<ordinal>第?)(?P<suffix>[余多几]?)"
    r"(?![0-9零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖])"
)


def _chinese_integer(text: str) -> int | None:
    """读取无单位的整数中文数词；不把年、比例或普通汉字并入数字。"""
    if text.isascii() and text.isdigit():
        return int(text)
    if not text or any(character not in _CHINESE_DIGITS and character not in "十百千万亿" for character in text):
        return None
    if not any(character in _CHINESE_DIGITS for character in text):
        return 10 if text == "十" else None
    if not any(character in "十百千万亿" for character in text):
        return int("".join(str(_CHINESE_DIGITS[c]) for c in text))
    compact = re.fullmatch(r"([零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖]*)([万亿])([零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖]*)", text)
    if compact:
        left, unit, right = compact.groups()
        scale = _CHINESE_COMPACT_UNITS[unit]
        left_value = _chinese_integer(left) if left else 1
        right_value = _chinese_integer(right) if right else 0
        return None if left_value is None or right_value is None else left_value * scale + right_value
    tokens = re.findall(r"[千百十]|[零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖]", text)
    total = 0
    position = 0
    while position < len(tokens):
        token = tokens[position]
        if token in _CHINESE_DIGITS:
            total += _CHINESE_DIGITS[token]
            position += 1
            continue
        unit = {"千": 1000, "百": 100, "十": 10}[token]
        digit = 0
        if position and tokens[position - 1] in _CHINESE_DIGITS:
            digit = total % 10
            total -= digit
        total += (digit or 1) * unit
        position += 1
    return total


def _number_context(text: str, start: int, end: int) -> tuple[str, bool]:
    """提取数字的比较/序数限定和日期语境，不依赖任何具体数值。"""
    before = text[max(0, start - 32):start]
    after = text[end:end + 12]
    qualifier = re.search(
        r"\b(?:no\s+less\s+than|no\s+more\s+than|more\s+than|less\s+than|at\s+least|at\s+most|"
        r"over|under|above|below|nearly|almost|about|approximately|around|roughly|top|first|second|third)\s*$",
        before, re.I,
    )
    relation = qualifier[0].strip().casefold() if qualifier else ""
    list_marker = bool(re.match(r"\s*(?:[.)]|[)）])", after) and re.match(r"\s*\d+[.)]\s*$", before))
    roman = text[start:end].upper() in {"I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII"}
    date = bool(re.match(r"\s*(?:st|nd|rd|th)?\s*(?:of\s+)?[A-Za-z]{3,9}\s*,?\s*(?:18|19|20)\d{2}\b", after, re.I)
                 or re.search(r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s*$", before, re.I)
                 or roman and re.match(r"\s*[.)]", after))
    return relation, date or list_marker


def _roman_integer(text: str) -> int | None:
    values = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    if not text or any(character not in values for character in text):
        return None
    total = 0
    for index, character in enumerate(text):
        value = values[character]
        total += -value if index + 1 < len(text) and value < values[text[index + 1]] else value
    return total


def _reconcile_chinese_numbers(
    source: str, target: str, source_counts: Counter[str], target_counts: Counter[str],
) -> None:
    """将同一原文数字的等价中文数词核销，保留限定语、序数和日期结构。"""
    target_decades = []
    for clause in re.split(r'[，,。；;]', target):
        explicit_century = None
        for match in re.finditer(r'(?<!\d)(?:(\d{1,2})世纪)?(\d0)年代', clause):
            if match[1] is not None:
                explicit_century = match[1]
            elif explicit_century is None:
                continue
            target_decades.append((explicit_century, match[2]))
    for match in re.finditer(r'(?<![A-Za-z0-9])((?:(?:18|19|20)\d0|2100))s\b', source):
        raw = match[1]
        if source_counts[raw] <= 0:
            continue
        century, decade = str(int(raw[:2]) + 1), raw[2:]
        for index, candidate in enumerate(target_decades):
            if candidate == (century, decade):
                source_counts[raw] -= 1
                target_decades.pop(index)
                break
    target_matches = list(_ZH_NUMBER.finditer(target))
    for number in NUMBER_RE.finditer(source):
        raw = number.group().lstrip("+-−")
        numeric_value = _chinese_integer(raw)
        if numeric_value is None or source_counts[raw] <= 0:
            continue
        relation, date = _number_context(source, number.start(), number.end())
        for match in target_matches:
            value = _chinese_integer(match["value"])
            if value != numeric_value or source_counts[raw] <= 0:
                continue
            suffix = match["suffix"]
            expected = {"多", "余"} if relation in {"more than", "over", "above", "at least", "no less than"} else {""}
            if suffix not in expected:
                continue
            if relation in {"first", "second", "third"} and match["ordinal"] != "第":
                continue
            if relation == "top" and match["ordinal"] != "第" and not re.search(
                    r"(?:排名|位列|位居|前)\s*$", target[:match.start()]):
                continue
            if date and "年" not in target[match.end():match.end() + 4] and "月" not in target[max(0, match.start()-4):match.start()]:
                continue
            source_counts[raw] -= 1
            break
    # 罗马章节号可自然地译为中文序号，但正文中的科学缩写不受此例外影响。
    for match in _ROMAN_NUMERAL_RE.finditer(source):
        raw = match.group()
        numeric_value = _roman_integer(raw)
        if numeric_value is None or source_counts[raw] <= 0:
            continue
        relation, marker = _number_context(source, match.start(), match.end())
        if not marker and not re.search(r"(?:^|[.;)])\s*$", source[:match.start()]):
            continue
        for candidate in target_matches:
            if _chinese_integer(candidate["value"]) == numeric_value:
                source_counts[raw] -= 1
                break


def _numeric_validation_text(source: str, target: str) -> tuple[str, str]:
    """生成只用于核对的文本：中文数词替换成同值阿拉伯数字，不改写译文。"""
    from decimal import Decimal

    source = re.sub(r'(?<=\d),(?=\d{3}(?:\D|$))', '', source)

    def expand_scale(match: re.Match[str]) -> str:
        value = Decimal(match[1]) * {'万': 10000, '亿': 100000000}[match[2]]
        return format(value.normalize(), 'f')

    target = re.sub(r'(?<![\d.])(\d+(?:\.\d+)?)\s*([万亿])(?![\dA-Za-z])', expand_scale, target)
    matches = list(_ZH_NUMBER.finditer(target))
    spans = []
    for match in matches:
        if match["value"].isascii() and match["value"].isdigit():
            surface = match["ordinal"] + match["value"] + match["suffix"]
        else:
            value = _chinese_integer(match["value"])
            if value is None:
                continue
            surface = match["ordinal"] + str(value) + match["suffix"]
        spans.append((match.start(), match.end(), surface))
    chars = list(target)
    for start, end, surface in reversed(spans):
        chars[start:end] = surface
    return source, "".join(chars)


def protected_counts(text: str, *, domain: DomainPack | None = None, caption: bool = False) -> dict[str, Counter[str]]:
    """提取必须保留的标记及出现次数。"""

    # DOI 链接常在列宽边界被拆成 ``https://doi.org/ 10.x/...``；先只合并
    # 这一种确定性 URL 断行，使译文中的正常完整链接不被误报为篡改。
    identifier_text = re.sub(
        r"(https?://doi\.org/)\s+(10\.\d{4,9}/[^\s)\]}>,;，。；：！？）】》\u3400-\u9fff]+)",
        r"\1\2",
        text,
        flags=re.IGNORECASE,
    )
    # PDF 版面引擎可能在连字符后插入断行空格，例如 ``HDI- MSDI`` 或
    # ``SSP5- 8.5``。缩写门禁只消除这一种版面空格，使正确合并后的译文
    # 仍可通过；原始文字、数字和其他标点检查保持不变。
    # 只拆分从词首开始的 ``andHDI`` 版面粘连。旧规则会在期刊艺术字
    # ``ChaNGE`` 内部制造不存在的 ``NGE`` 缩写。
    abbreviation_source = caption_body(text)[0] if caption else text
    if _NUMBERED_UPPERCASE_HEADING.fullmatch(abbreviation_source):
        abbreviation_source = _NUMBERED_HEADING_WORDS.sub(
            lambda match: match[0].lower(), abbreviation_source
        )
    abbreviation_text = re.sub(
        r"(?<![A-Za-z0-9])([a-z]+)(?=[A-Z]{2})",
        r"\1 ",
        glossary_abbreviation_text(abbreviation_source, domain),
    )
    abbreviation_text = re.sub(
        r"(?<=[A-Z0-9])-\s+(?=[A-Z0-9])",
        "-",
        abbreviation_text,
    )
    # 只有紧随图号的 FIG.、FIGS. 和 FIGURES 是可翻译的标签；其他缩写语境照常核验。
    abbreviation_text = re.sub(
        r"(?<![A-Za-z0-9])(?:FIG(?=\.\s*[A-Z]?\d)|FIGS(?=\.?\s*[A-Z]?\d)|FIGURES(?=\.?\s+[A-Z]?\d))",
        "fig", abbreviation_text,
    )
    # SCOPE 也是真实模型名。只有处于普通并列标题的末项时，才按“范围”识别。
    abbreviation_text = re.sub(
        r"(\bDATA TYPES,\s+CONTRIBUTIONS,\s+AND )SCOPE(?=[.。]?\s*[)）]?\s*$)",
        r"\1scope",
        abbreviation_text,
    )
    address_regions = set(ADDRESS_REGION_RE.findall(abbreviation_text))
    abbreviation_exclusions = {
        value for value in (
            GEOGRAPHIC_ABBREVIATION_EXCLUSIONS
            | address_regions
            | set(_ordinary_heading_words(text))
        )
        if not re.search(rf'[（(]\s*{re.escape(value)}\s*[)）]', text)
    }
    abbreviation_text = DATA_FIELD_RE.sub(" ", abbreviation_text)
    abbreviation_text = DOI_RE.sub(" ", abbreviation_text)
    abbreviation_text = URL_RE.sub(" ", abbreviation_text)
    abbreviations = (
        value
        for value in ABBREVIATION_RE.findall(abbreviation_text)
        if value not in abbreviation_exclusions
    )
    kelvin_initials = dotted_kelvin_initials(text)
    number_text = re.sub(r'(?<=\d),(?=\d{3}(?:\D|$))', '', text)
    return {
        "formula": Counter(FORMULA_RE.findall(text)),
        "style": Counter(STYLE_RE.findall(text)),
        "url": _clean_identifiers(URL_RE.findall(identifier_text)),
        "doi": _clean_identifiers(DOI_RE.findall(identifier_text)),
        "data_field": Counter(DATA_FIELD_RE.findall(text)),
        "number": Counter(NUMBER_RE.findall(number_text)),
        "abbreviation": Counter(abbreviations),
        "unit": Counter(match.group(0) for match in UNIT_RE.finditer(text)
                        if match.start() not in kelvin_initials),
    }


_TERM_SEPARATOR = r"[\s\u2010\u2011\u2012\u2013-]+"


@lru_cache(maxsize=4096)
def _term_pattern(term: str, legacy: bool) -> re.Pattern[str]:
    # 使用实际词边界排除 spatio-temporal 等复合词的后半截。保留原词形，
    # 允许 PDF 文本层的空白和连接号变体，以及明确可复核的末词复数。
    left_boundary = r"(?<![A-Za-z0-9_\u2010\u2011\u2012\u2013-])"
    if legacy:
        # 已记录 1.1.0 的旧运行沿用原先的命中条件，避免补跑时新增术语要求。
        return re.compile(r"(?<![A-Za-z0-9\-\u2010\u2011])" + re.escape(term), re.IGNORECASE)
    words = re.split(_TERM_SEPARATOR, term)
    last = words[-1]
    plural = {"analysis": "analyses", "index": "indices", "matrix": "matrices"}.get(last.lower())
    if plural:
        tail = rf"(?:{re.escape(last)}|{plural})"
    elif last.islower() and last.isalpha() and re.search(r"[^aeiou]y$", last):
        tail = re.escape(last[:-1]) + r"(?:y|ies)"
    elif last.islower() and last.isalpha() and not last.endswith("s"):
        suffix = "es" if last.endswith(("x", "ch", "sh")) else "s"
        tail = re.escape(last) + rf"(?:{suffix})?"
    else:
        tail = re.escape(last)
    pattern = _TERM_SEPARATOR.join([*(re.escape(word) for word in words[:-1]), tail])
    return re.compile(left_boundary + pattern + r"(?![A-Za-z0-9_])", re.IGNORECASE)


def source_term_is_present(text: str, term: str) -> bool:
    """判断原文是否出现给定词形或受支持的复数。"""

    return _term_pattern(term, False).search(text) is not None


def _legacy_glossary(domain: DomainPack) -> bool:
    return domain.pack_id == "atmospheric-science" and domain.version == "1.1.0"


def _glossary_hits(text: str, domain: DomainPack) -> list[tuple[re.Match[str], GlossaryEntry]]:
    legacy = _legacy_glossary(domain)
    if not legacy:
        # 屏蔽网址内部，并保留坐标，供保护原文缩写时定位大小写来源。
        def hide_address(match: re.Match[str]) -> str:
            return "|" * len(match.group())

        text = DOI_RE.sub(hide_address, _VALIDATION_URL_RE.sub(hide_address, text))
    matches = [
        (match, entry)
        for entry in domain.glossary
        for match in _term_pattern(entry.source, legacy).finditer(text)
    ]
    matched = []
    end = 0
    # 同一处「reference crop evapotranspiration」使用完整词条。短词在同段
    # 的其他位置独立出现时仍检查，词库顺序不决定长短词的适用范围。
    for match, entry in sorted(matches, key=lambda item: (item[0].start(), -item[0].end())):
        if legacy or match.start() >= end:
            matched.append((match, entry))
            end = match.end()
    return matched


def match_glossary(text: str, domain: DomainPack) -> list[tuple[str, GlossaryEntry]]:
    """按首次出现顺序返回不重复的实际词形和词条，供请求与验收共用。"""

    return list(dict.fromkeys((match.group(), entry) for match, entry in _glossary_hits(text, domain)))


def glossary_abbreviation_text(text: str, domain: DomainPack | None) -> str:
    """为缩写识别调整已知术语中的排版大写，保持原文字符坐标。"""

    if domain is None or _legacy_glossary(domain) or ABBREVIATION_RE.search(text) is None:
        return text
    pieces = []
    start = 0
    for match, entry in _glossary_hits(text, domain):
        # 全大写图题中的 SOIL MOISTURE 是术语。词条内显式登记的缩写、
        # 词条之外出现的缩写及所有数字仍按各自的原规则保护。
        known_abbreviations = set(ABBREVIATION_RE.findall(entry.source))

        def normalize_token(token: re.Match[str]) -> str:
            value = token.group()
            return value if value in known_abbreviations else value.lower()

        pieces.extend((text[start:match.start()], ABBREVIATION_RE.sub(normalize_token, match.group())))
        start = match.end()
    pieces.append(text[start:])
    return "".join(pieces)


_CALENDAR_YEAR = r"(?:18|19|20)\d{2}"
_DATED_IMPACT = r"(?:affected|extended|reached|spread)\b"
# “the … events”也可能是真次数。只有同句随后按另一个年份并列叙述影响，
# 才把这两个有序端点作为事件日期。频率、抽样计数和不同物理单位不匹配。
_DATED_EVENTS = re.compile(
    rf"\bthe\s+(?P<years>(?P<first>{_CALENDAR_YEAR})\s*[-‐‑–—]\s*(?P<last>{_CALENDAR_YEAR}))\s+events?\b"
    rf"(?=\s+{_DATED_IMPACT}[^.!?;,]*,\s*(?:and|while|whereas)\s+"
    rf"{_CALENDAR_YEAR}(?:\s+and\s+{_CALENDAR_YEAR})?\s+(?:also\s+)?{_DATED_IMPACT})", re.I)
_ZH_DATED_EVENTS = re.compile(
    rf"(?<!\d)(?P<years>(?P<first>{_CALENDAR_YEAR})\s*年?\s*(?P<join>[-‐‑–—至到和及])\s*(?P<last>{_CALENDAR_YEAR}))"
    r"(?:\s*年(?:期间|间)?(?:内)?(?:发生|出现)?的?\s*(?:[高低]?\s*[A-Z]{2,}[A-Z0-9]*\s*)?|\s*)事件"
    r"(?!\s*(?:[/／·⋅每⁻^]|(?:yr|years?)\b|年\s*[-−⁻]))")


def calendar_event_ranges(text: str) -> list[re.Match[str]]:
    """返回有同句年份对照的事件日期，匹配位置同时供模型提示和翻译合同使用。"""
    return [m for m in _DATED_EVENTS.finditer(text) if m["first"] < m["last"]]


def scientific_quantities(text: str):
    """在翻译链路统一读取数字、单位、完整统计分母及其原文位置。"""
    excluded = [match.span() for pattern in (URL_RE, DOI_RE, FORMULA_RE, STYLE_RE)
                for match in pattern.finditer(text)]
    excluded.extend(m.span("years") for m in calendar_event_ranges(text))
    return find_quantities(text, excluded, statistics=True)


def _standalone_unit_counts(text: str) -> tuple[Counter[str], bool]:
    """统计独立单位，并记录会被误读为“事件×年”的普通英语名词。"""
    # 只在计数时规范中文分母的位置，不把相邻数值拼成新的数值/单位对。
    text = re.sub(r"每([年天日])的?秒数", r"秒/\g<1>", text)
    units: Counter[str] = Counter()
    event_year_prose = False
    for start, end, label in standalone_units(text, exclude_dotted_initials=True):
        # 独立单位按因子排序。只有这两种带限定词的普通词组应排除；
        # 同段的 event·year 和 event yr−1 仍须分别保留乘积和频率。
        if label == "event yr":
            phrase = text[start:end]
            event_year = (re.fullmatch(r"event\s+years?", phrase, re.I)
                          and re.search(r"\bthe\s+\Z", text[:start], re.I))
            multi_year_event = (re.fullmatch(r"year\s+events?", phrase, re.I)
                                and re.search(r"\bmulti[-‐‑]\Z", text[:start], re.I))
            if event_year or multi_year_event:
                event_year_prose = True
                continue
        units[label] += 1
    return units, event_year_prose


def unresolved_statistical_denominator(source: str) -> str | None:
    """只有一处无法自动解释的分母时，才给出可在同一位置手工确认的源文短语。"""
    unresolved = [quantity.unknown_denominator for quantity in scientific_quantities(source)
                  if quantity.unknown_denominator is not None]
    return unresolved[0] if len(unresolved) == 1 else None


def _has_local_denominator(text: str, start: int, end: int) -> bool:
    """确认只能解决分母含义不确定；译文必须在同一处明确写出统计对象。"""
    before = text[max(0, start - 48):start]
    after = text[end:end + 48]
    return bool(re.search(r'每[\u3400-\u9fff \t]{2,32}$', before)
                or re.match(r'[ \t]*[/／][ \t]*[^\W\d_]', after))


def _anchor_sentence_break(text: str, match: re.Match[str], anchors: Mapping[str, str]) -> bool:
    # 只放行闭合的量纲后接普通句号、空格和新主语的形式。PDF 的空格可能
    # 在下一个固定锚点内。没有原字形证据或语法不明确时，仍保护小数点。
    left, _, right = match.group().partition('.')
    unit = anchors.get(left, '').strip()
    if not (unit.startswith('(') and unit.endswith(')')
            and re.fullmatch(r'\s+[^\W\d]\w*', anchors.get(right, ''))
            and re.match(r'\s+(?:is|are|was|were)\b', text[match.end():])):
        return False
    quantity = '1 ' + unit[1:-1]
    return any(q.start == 0 and q.end == len(quantity) for q in scientific_quantities(quantity))


def scientific_literal_spans(text: str, *, anchor_text: Mapping[str, str] | None = None) -> list[tuple[int, int]]:
    """保护版面占位符拆开的数值，以及语法明确的整行数学表达式。

    只处理有公式占位符的表达式；正文中的小写词不推断为变量。完整函数式
    必须由标识符、标记和数学分隔符构成，不能含相邻自然语言单词。
    """
    if not FORMULA_RE.search(text):
        return []
    token = r"(?:\d+|\{v\d+\})"
    decimals = list(re.finditer(token + r"(?:\." + token + r")+", text))
    math_only = (re.match(r"^[A-Za-z_]\w*\(", text.strip())
                 and re.fullmatch(r"(?:\{v\d+\}|[A-Za-z0-9_]|[\s,().+*/=<>≤≥−-])+", text)
                 and not re.search(r"[A-Za-z_]\w*\s+[A-Za-z_]\w*", FORMULA_RE.sub("@", text)))
    numeric_only = re.fullmatch(r"(?:\{v\d+\}|[0-9\s.,+~<>≤≥−-])+", text)
    if math_only or numeric_only:
        return [(0, len(text))]
    return [match.span() for match in decimals
            if not anchor_text or not _anchor_sentence_break(text, match, anchor_text)]


# 仅供门禁使用：不改变 Provider 的原文、保护范围、请求或重试策略。
# 无协议的 www 地址与带协议网址同样必须逐字保留；不把普通英文正文当网址。
_VALIDATION_URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s)\]}>,;，。；：！？）】》\u3400-\u9fff]+", re.IGNORECASE
)
_SPACED_ZH_FIGURE_PANEL = re.compile(
    r"(?P<label>图[ \t\u00a0\u202f\u3000]*(?P<number>[A-Za-z]?\d+))"
    r"[ \t\u00a0\u202f\u3000]+(?P<panel>[A-Za-z])(?![A-Za-z\d_])"
)


def _quantity_validation_text(text: str) -> str:
    """将面积/体积名称和明确倍率规范到既有量值语法，不做物理换算。

    此副本只用于校验，绝不写回译文；倍率仍绑定原来的数值和单位，避免
    million 遗漏或平方变长度被当成等价译法。单独的 million 普通用词不处理。
    """
    text = re.sub(r'(?<![\d.])(\d+(?:\.\d+)?)\s*万(?=年前)',
                  lambda match: str(int(float(match[1]) * 10000)), text)
    text = re.sub(r'(\d+(?:\.\d+)?)\s*年前', r'\1 yr前', text)
    units = {"kilometer": "km", "kilometre": "km", "meter": "m", "metre": "m"}
    # 中文把频率分母放在数值之前；仅规范明确的“每年…N次”结构，
    # 比较词和数值原样保留，不把相隔任意句子的“年”“事件”拼成单位。
    text = re.sub(r'每(十年|年|天|日|小时)(平均)?(不到|少于|超过|约)?\s*'
                  r'(\d+(?:\.\d+)?(?:\s*[–—~-]\s*\d+(?:\.\d+)?)?)\s*(?:次事件|个事件|次|事件)(?![/每])',
                  lambda m: (m[2] or '') + (m[3] or '') + m[4] + ' event/' + m[1], text)
    text = re.sub(
        r"\b(square|cubic)\s+(kilometers?|kilometres?|meters?|metres?)\b",
        lambda m: units[m[2].removesuffix("s")] + ("²" if m[1] == "square" else "³"),
        text,
    )
    # 仅在数值后、明确面积/体积单位前识别倍率，保留范围两端与精度。
    scales = {"million": "6", "百万": "6", "billion": "9", "十亿": "9", "thousand": "3", "千": "3"}
    return re.sub(
        r"(?<=\d)\s*(million|billion|thousand|百万|十亿|千)\s*(?=(?:km|m)[²³]|平方(?:千米|公里|米)|立方米)",
        lambda m: "×10^" + scales[m[1]] + " ", text,
    )


# decade 按十年计算。仅规范有明确整数的独立时间跨度，不动年代名称、
# 约数、复合频率单位或原译文。中文全写的整十年也能与阿拉伯数字核对。
_INTEGER_DURATION = r"(?:[0-9]+\s*[–—~-]\s*)?[0-9]+\s*(?:[-‑]\s*)?"
_PLAIN_DECADE_DURATION = re.compile(_INTEGER_DURATION + r"(?P<unit>decades?|个?十年)", re.IGNORECASE)
_ENGLISH_YEAR_DURATION = re.compile(_INTEGER_DURATION + r"(?:years?|yr)", re.IGNORECASE)
_CHINESE_DECADE_YEARS = re.compile(
    r"(?<![0-9零〇一二两三四五六七八九十百千万亿数几多好个第每/／])"
    r"(?:(?P<count>[一二两三四五六七八九])个十年|(?P<tens>[二三四五六七八九])?十年)"
    r"(?![零〇一二两三四五六七八九十百千万亿代])"
)
_CHINESE_DIGIT = {character: digit for digit, character in enumerate("零一二三四五六七八九")} | {"两": 2}


def _decade_duration(text: str, quantity: Quantity) -> re.Match[str] | None:
    if quantity.unit != (("decade", 1),):
        return None
    return _PLAIN_DECADE_DURATION.fullmatch(text[quantity.start:quantity.end])


def _quantity_validation_key(text: str, quantity: Quantity) -> str:
    if _decade_duration(text, quantity) is None:
        return quantity.signature
    years = "–".join(value.lstrip("0") + "0" for value in quantity.values)
    return years + " yr"


# 源文的分图证据来自编号图题中明确指向图面的成对交错编号，不能把坐标、
# 显著性字母或数学变量一律当作分图。译文可使用中文标点、连词及全角括号。
_CAPTION_START = re.compile(r"^\s*(?:Figure|Fig\.)\s+[A-Z]?\d+(?=[\s.:])", re.I)
_PANEL_CUE = re.compile(r"\b(?:plots?|panels?)\s*(?:\(|\b(?:appl(?:y|ies)|refers?|corresponds?)\b)", re.I)
_PANEL_SEPARATOR = r"\s*(?:[,，、/](?:\s*(?:and\b|和|及|与))?|\band\b|和|及|与)\s*"
_SOURCE_PANEL_LIST = re.compile(r"\(\s*([a-z](?:" + _PANEL_SEPARATOR + r"[a-z]){2,})\s*\)")
_TARGET_PANEL_LIST = re.compile(r"(?<![A-Za-z0-9_])[a-z](?:" + _PANEL_SEPARATOR + r"[a-z])+(?![A-Za-z0-9_])")


def figure_panel_groups(source: str) -> list[tuple[str, ...]]:
    """取需要保留的分栏编号及原文出现次数；不据画幅位置纠正出版物的图注。"""
    if not _CAPTION_START.match(source):
        return []
    confirmed = set()
    for sentence in re.split(r"[.!?](?=\s|$)", source):
        if not _PANEL_CUE.search(sentence):
            continue
        groups = [tuple(re.split(_PANEL_SEPARATOR, s)) for s in _SOURCE_PANEL_LIST.findall(sentence)]
        if len(groups) != 2:
            continue
        left, right = sorted(groups)
        alphabet = "abcdefghijklmnopqrstuvwxyz"[:2 * len(left)]
        if left == tuple(alphabet[::2]) and right == tuple(alphabet[1::2]):
            confirmed.update((left, right))
    # 同一组还可能在前一句出现；先前已译出的那一次不能抵消后一句的遗漏。
    return [group for s in _SOURCE_PANEL_LIST.findall(source)
            if (group := tuple(re.split(_PANEL_SEPARATOR, s))) in confirmed]


def validate_translation(
    source: str,
    target: str,
    domain: DomainPack | None = None,
    *,
    require_cjk: bool = True,
    confirmed_denominator: str | None = None,
    anchor_text: Mapping[str, str] | None = None,
    caption: bool = False,
) -> list[str]:
    """返回全部合同错误；空列表才允许译文进入渲染阶段。"""

    errors: list[str] = []
    if not target.strip():
        return ["译文为空"]
    caption = caption and source_caption_label(source) is not None
    if caption:
        errors.extend(caption_label_errors(source, target))

    # C0/C1/DEL 是控制码，不是科学符号。拒绝而不删除：字符若来自源 PDF，
    # 需要先核对源字形；若模型新添，则由重试或人工修订纠正，避免到排版才报缺字。
    import unicodedata
    for index, character in enumerate(target):
        if unicodedata.category(character) == 'Cc' and character not in '\n\r\t':
            context = target[max(0, index-18):index+19]
            origin = '原文也包含此字符，须核对源字形' if character in source else '原文不包含此字符'
            errors.append(f"character 不可见控制字符 U+{ord(character):04X}，译文第 {index+1} 字符；{origin}；上下文 {context!r}")
    source_counts = protected_counts(source)
    target_counts = protected_counts(target)
    for category in ("formula", "style", "url", "doi", "data_field"):
        if source_counts[category] != target_counts[category]:
            errors.append(
                f"{category} 标记不一致：期望 {dict(source_counts[category])!r}，"
                f"实际 {dict(target_counts[category])!r}"
            )

    panel_groups = figure_panel_groups(source)
    if panel_groups:
        # 只规范这一项检查所看的字母，不改译文。分图也可逐字母加括号。
        target_labels = re.sub(r"[(（]\s*([a-z])\s*[)）]", r"\1", target)
        translated_groups = Counter(tuple(re.split(_PANEL_SEPARATOR, m[0]))
                                    for m in _TARGET_PANEL_LIST.finditer(target_labels))
        missing = Counter(panel_groups) - translated_groups
        if missing:
            labels = "、".join("(" + ", ".join(group) + ")" for group in missing.elements())
            errors.append(f"figure_panel 图注缺少完整分图组 {labels}；保留各字母与对应对象的分组。")

    # 科学表达式内部的小数点和小写变量不能翻译成句号或人名。
    literal_spans = scientific_literal_spans(source, anchor_text=anchor_text)
    target_compact = re.sub(r"\s+", "", target)
    for start, end in literal_spans:
        literal = re.sub(r"\s+", "", source[start:end])
        if target_compact.count(literal) < re.sub(r"\s+", "", source).count(literal):
            errors.append(f"scientific_literal 科学表达式改变：{source[start:end]!r}")

    # 数值与单位必须成对一致，不能靠交换两处单位骗过独立计数。
    # 仅做别名/乘除幂表示归一；不换算hPa到Pa或摄氏度到K。
    # 图表编号已经按独立标签核对。其数字或罗马序号不能抵消正文中的量或缩写。
    source_content = caption_body(source)[0] if caption else source
    target_content = caption_body(target, translated=True)[0] if caption else target
    quantity_source = _quantity_validation_text(source_content)
    quantity_target = _quantity_validation_text(target_content)
    number_source, number_target = _numeric_validation_text(source_content, target_content)
    if _SPACED_ZH_FIGURE_PANEL.search(quantity_target):
        # 只在校验副本中连接原文已经证明的分图号，且译文的数字必须紧跟图标签。
        # “图3 与 7 d”中的时长以及没有原文分图证据的单位保持原样。
        source_panels = {panel for labels, _ in figure_references(quantity_source) for panel in labels}
        quantity_target = _SPACED_ZH_FIGURE_PANEL.sub(
            lambda m: m['label'] + m['panel']
            if (m['number'] + m['panel']).lower() in source_panels else m[0],
            quantity_target,
        )
    source_dates = calendar_event_ranges(quantity_source)
    if source_dates:
        # 按端点和出现次数对应年份，再让其余位置走原有量值合同。同一段里即使
        # 有数值相同的真次数或物理量，也不能借用已经作为日期核销的数字。
        remaining_dates = Counter((m["first"], m["last"]) for m in source_dates)
        target_dates = []
        # 明示“年”的日期优先；“2018–2019事件”这种旧稿短写本身也可指次数。
        chinese_dates = sorted(_ZH_DATED_EVENTS.finditer(quantity_target), key=lambda m: "年" not in m[0])
        for match in [*calendar_event_ranges(quantity_target), *chinese_dates]:
            years = (match["first"], match["last"])
            if (match.re is _ZH_DATED_EVENTS and match["join"] in ("和", "及")
                    and int(years[1]) != int(years[0]) + 1):
                continue  # 两个不相邻的年份不能代替覆盖中间年份的范围。
            if remaining_dates[years]:
                remaining_dates[years] -= 1
                target_dates.append(match.span("years"))
        for (first, last), count in remaining_dates.items():
            if count:
                errors.append(f"quantity 须保留事件发生的年份范围 {first}–{last}（缺 {count} 处），不可译成事件次数。")
        quantity_source = hide_spans(quantity_source, [m.span("years") for m in source_dates])
        quantity_target = hide_spans(quantity_target, target_dates)
    source_quantities = scientific_quantities(quantity_source)
    source_decade_keys = {_quantity_validation_key(quantity_source, q) for q in source_quantities
                          if _decade_duration(quantity_source, q)}
    target_quantities = scientific_quantities(quantity_target)
    if source_decade_keys:
        # 复用首次解析的范围，防止把“每十年2.77次”中的分母当成独立持续时间。
        def spell_out_years(match: re.Match[str]) -> str:
            if any(q.start < match.end() and q.end > match.start() for q in target_quantities):
                return match[0]
            years = 10 * _CHINESE_DIGIT[match['count'] or match['tens'] or '一']
            return f"{years} 年"

        quantity_target = _CHINESE_DECADE_YEARS.sub(spell_out_years, quantity_target)
        target_quantities = scientific_quantities(quantity_target)
    required = Counter(_quantity_validation_key(quantity_source, q) for q in source_quantities)
    available = Counter(_quantity_validation_key(quantity_target, q) for q in target_quantities)
    missing_quantities = required - available
    if missing_quantities:
        errors.append(f"quantity 数值/单位配对缺失或改变：{dict(missing_quantities)!r}；译文配对：{dict(available)!r}")
    # 未掌握的分母可原样引用；若需中文改写，确认须绑定唯一的源文对象和该数值。
    # 底层数值/单位配对、已识别的分母和其他内容检查始终照常执行。
    unknown_source = [q for q in source_quantities if q.unknown_denominator is not None]
    unknown_target = Counter((q.signature, q.unknown_denominator.casefold())
                             for q in target_quantities if q.unknown_denominator is not None)
    for quantity in unknown_source:
        key = (quantity.signature, quantity.unknown_denominator.casefold())
        if unknown_target[key]:
            unknown_target[key] -= 1
            continue
        matches = [target for target in target_quantities if target.values == quantity.values]
        if (len(unknown_source) == 1 and confirmed_denominator == quantity.unknown_denominator
                and len(matches) == 1 and matches[0].signature == quantity.signature
                and matches[0].unknown_denominator is None
                and _has_local_denominator(quantity_target, matches[0].start, matches[0].end)):
            continue
        errors.append(f"quantity_review 统计分母待核对：原文“{quantity.unknown_denominator}”；"
                      f"请核对对应的 {quantity.signature} 按什么对象统计。")
    source_free = hide_spans(quantity_source, [(q.start, q.end) for q in source_quantities])
    # 未匹配的目标物理量不能吞掉普通原文数字，例如15°N译成北纬15度。
    matched = required.copy()
    target_spans = []
    for quantity in target_quantities:
        key = _quantity_validation_key(quantity_target, quantity)
        if matched[key] > 0:
            target_spans.append((quantity.start, quantity.end))
            matched[key] -= 1
        if require_cjk and key in required:
            duration = _decade_duration(quantity_target, quantity)
            surface = quantity_target[quantity.start:quantity.end]
            if (duration and duration['unit'] != '个十年'
                    or key in source_decade_keys and _ENGLISH_YEAR_DURATION.fullmatch(surface)):
                errors.append(f"quantity 十年时间跨度须用自然中文：{surface!r}，"
                              "例如将 2 decades 译为 20 年。")
    target_free = hide_spans(quantity_target, target_spans)
    source_remaining = protected_counts(source_free, domain=domain)
    target_remaining = protected_counts(target_free)
    source_figures = list(figure_references(source_free))
    if source_figures:
        target_figures = list(figure_references(target_free))
        expected_panels = Counter(label for labels, _span in source_figures for label in labels)
        actual_panels = Counter(label for labels, _span in target_figures for label in labels)
        missing_panels = expected_panels - actual_panels
        if missing_panels:
            errors.append(f"figure_panel 图引用缺少分图号：{dict(missing_panels)!r}。")
        # 分图已按编号、字母和次数逐项核对。范围展开、缩写数字不必重复，
        # 图号也不能挪作其他数值。这里仅替换数字计数，其他科学标记照常核对。
        source_remaining['number'] = Counter(NUMBER_RE.findall(hide_spans(source_free, [s for _, s in source_figures])))
        target_remaining['number'] = Counter(NUMBER_RE.findall(hide_spans(target_free, [s for _, s in target_figures])))
    _reconcile_chinese_numbers(number_source, number_target,
                               source_remaining["number"], target_remaining["number"])
    source_remaining["unit"], event_year_prose = _standalone_unit_counts(source_free)
    target_remaining["unit"], _ = _standalone_unit_counts(target_free)
    # 旧译文有时用括注补入误识别的量纲。原文如有真实乘积（裸单位或数值配对）
    # 仍允许保留其说明；quantity 类错误会归档旧错段并单独重译。
    if (event_year_prose and not source_remaining["unit"]["event yr"]
            and re.search(r"[(（]\s*event\s+yr\s*[)）]", target_free, re.I)
            and not any(unit_label(q.unit) == "event yr" for q in source_quantities)):
        errors.append("quantity 译文新增原文没有的量纲括注 event yr")
    # 非物理量区域仍使用既有科学标记门禁，不放宽数字、变量及公式要求。
    for category in ("number", "abbreviation", "unit"):
        missing = source_remaining[category] - target_remaining[category]
        if missing:
            # 用同一校验计数给出缺口证据；只列失败标记，不改变门禁判定。
            expected = {token: source_remaining[category][token] for token in missing}
            actual = {token: target_remaining[category][token] for token in missing}
            errors.append(f"{category} 标记缺失：{dict(missing)!r}；原文要求 {expected!r}；译文实际 {actual!r}")

    if STYLE_RE.findall(source) != STYLE_RE.findall(target):
        errors.append(f"style 标签顺序改变：原文 {STYLE_RE.findall(source)!r}；译文 {STYLE_RE.findall(target)!r}")

    if literal_spans == [(0, len(source))]:
        require_cjk = False
    # 先核对所有网址，再从中文要求中排除网址字符。含真实长正文的片段
    # 仍需中文；网址删改不能借此绕过门禁。既有 URL/DOI 检查仍保留。
    bare_source = [m.group() for m in _VALIDATION_URL_RE.finditer(source) if m.group().lower().startswith("www.")]
    bare_target = [m.group() for m in _VALIDATION_URL_RE.finditer(target) if m.group().lower().startswith("www.")]
    if _clean_identifiers(bare_source) != _clean_identifiers(bare_target):
        errors.append(f"url 网址标记不一致：原文 {_clean_identifiers(bare_source)!r}；译文 {_clean_identifiers(bare_target)!r}")
    prose = _VALIDATION_URL_RE.sub("", source)
    if require_cjk and not CJK_RE.search(target_content):
        if _NUMBERED_UPPERCASE_HEADING.fullmatch(prose) and _NUMBERED_HEADING_WORDS.search(prose):
            errors.append("编号小节标题缺少中文译文")
        elif (len(ENGLISH_RE.findall(prose)) >= 40
              and not _looks_like_literal_list_or_schema(source)):
            errors.append("长正文片段缺少中文译文")

    glossary_matches = match_glossary(source, domain) if domain is not None else ()
    if require_cjk and (mixed_words := _MIXED_PROSE_WORD.findall(target_content)):
        # 仅核对被两侧汉字直接夹住、在原文没有依据的独立小写词。
        # 可由原生锚点、匹配词库条目或显式单位证明的英文表面形式仍可保留。
        witnesses = [source, *(anchor_text or {}).values(), *(entry.target for _, entry in glossary_matches)]
        supported = {word.casefold() for witness in witnesses for word in re.findall(r"[A-Za-z]+", witness)}
        for word in dict.fromkeys(mixed_words):
            if word not in supported and not find_quantities("1 " + word):
                errors.append(f"mixed_prose 中文正文夹有原文未出现的英文词 {word!r}。"
                              "请依据原文译成自然中文，并保留既有专名和公式标记。")

    if glossary_matches:
        target_folded = target.casefold()
        checked_terms = set()
        for _, entry in glossary_matches:
            if entry.required and entry.source not in checked_terms:
                checked_terms.add(entry.source)
                if entry.target.casefold() not in target_folded:
                    errors.append(
                        f"领域术语缺失：{entry.source!r} 必须译为包含 {entry.target!r}"
                    )
    return errors



_CODE_OP_RE = re.compile(r"(?:===|!==|=>|&&|\|\||::=|::|:=|\+=|-=|\*=|/=)")
_CODE_KW_DECL_RE = re.compile(
    r"\b(?:function|const|let|var|return|export|import|async|await|def|class|struct|impl|enum|interface|typedef|public|private|protected|void|nullptr|elif|foreach|switch|try|catch|throw|finally|typeof|instanceof)\b"
)
_CODE_CALL_RE = re.compile(r"\b[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)+\s*\(")
_CODE_FUNC_ARROW_RE = re.compile(r"\b[a-zA-Z_]\w*\s*=>\s*|\([^)]{0,80}\)\s*=>\s*")
_CODE_CAMEL_IDENT_RE = re.compile(r"\b[a-z]+[A-Z][A-Za-z0-9_]*\b")
_CODE_SNAKE_IDENT_RE = re.compile(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b")
_CODE_SYNTAX_CHARS_RE = re.compile(r"[{};]")
_CODE_PROSE_RUN_RE = re.compile(r"(?:\b[A-Za-z]{2,}\b(?:\s+|,\s+)){6,}\b[A-Za-z]{2,}\b")
_CODE_PROSE_STOPWORDS_RE = re.compile(
    r"\b(?:the|this|that|these|those|which|where|when|while|however|therefore|moreover|furthermore|because|although|between|through|during|within|without|results|figure|table|section|paper|model|models|method|methods|approach|shows|show|demonstrate|propose|evaluate|experiment|experiments|performance|dataset|training|learning|using|based|their|our|we|are|was|were|have|has|had|can|could|should|would|may|might|also|from|into|with|such|only|both|each|other|more|most|than|then|over|under|about|after|before)\b",
    re.I,
)


def _looks_like_code_or_literal_table(text: str) -> bool:
    """高精度识别代码片段与原始字符表：无需翻译成中文，保留原文并照常核验科学标记。"""
    if not text:
        return False
    cleaned = FORMULA_RE.sub(" ", text).strip()
    if len(cleaned) < 20 or CJK_RE.search(cleaned):
        return False
    tokens = cleaned.split()
    if len(tokens) <= 2 and max(len(t) for t in tokens) >= 40 and not _VALIDATION_URL_RE.search(cleaned):
        return True
    words = re.findall(r"[A-Za-z]{2,}", cleaned)
    if not words:
        return False
    if len(_CODE_PROSE_STOPWORDS_RE.findall(cleaned)) / max(len(words), 1) >= 0.15:
        return False
    prose_runs = _CODE_PROSE_RUN_RE.findall(cleaned)
    prose_run_words = sum(len(re.findall(r"[A-Za-z]{2,}", run)) for run in prose_runs)
    if prose_run_words >= 12 and prose_run_words / max(len(words), 1) >= 0.30:
        return False
    if cleaned.count("{") >= 1 and len(re.findall(r'"[A-Za-z_][A-Za-z0-9_-]*"\s*:', cleaned)) >= 3:
        return True
    op_hits = len(_CODE_OP_RE.findall(cleaned))
    kw_hits = len(_CODE_KW_DECL_RE.findall(cleaned))
    call_hits = len(_CODE_CALL_RE.findall(cleaned))
    arrow_hits = len(_CODE_FUNC_ARROW_RE.findall(cleaned))
    syntax_hits = len(_CODE_SYNTAX_CHARS_RE.findall(cleaned))
    ident_hits = len(_CODE_CAMEL_IDENT_RE.findall(cleaned)) + len(_CODE_SNAKE_IDENT_RE.findall(cleaned))
    score = (
        (3 if op_hits >= 2 else 1 if op_hits == 1 else 0)
        + (2 if arrow_hits >= 1 else 0)
        + (3 if call_hits >= 2 else 1 if call_hits == 1 else 0)
        + (2 if kw_hits >= 2 else 1 if kw_hits == 1 else 0)
        + (2 if syntax_hits >= 3 else 1 if syntax_hits >= 1 else 0)
        + (1 if ident_hits >= 2 else 0)
    )
    has_hard_code = (
        op_hits >= 1
        or arrow_hits >= 1
        or call_hits >= 2
        or (kw_hits >= 2 and syntax_hits >= 2)
        or (call_hits >= 1 and syntax_hits >= 2)
        or (bool(re.search(r"\b(?:def|class)\s+[A-Za-z_]\w*\s*[\(:]", cleaned))
            and (call_hits >= 1 or kw_hits >= 2 or ident_hits >= 1))
    )
    return has_hard_code and score >= 5


def read_jsonl(path: Path) -> list[dict[str, object]]:
    """严格读取 JSONL；坏行必须阻止后续阶段。"""

    rows: list[dict[str, object]] = []
    with path.open(encoding="utf-8-sig") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_number} 不是合法 JSONL：{exc}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{line_number} 每行必须是 JSON 对象")
            rows.append(row)
    return rows


def write_jsonl_atomic(path: Path, rows: list[dict[str, object]]) -> None:
    """同目录临时写入后原子替换，避免中断留下半份译文。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    temporary.replace(path)


def validate_translation_files(
    segments_path: Path,
    translations_path: Path,
    domain: DomainPack | None = None,
    *,
    reference_segment_ids: set[str] | frozenset[str] = frozenset(),
    reference_policy: str = "preserve",
    passthrough_segment_ids: set[str] | frozenset[str] = frozenset(),
) -> None:
    """核对两个 JSONL 的身份闭合和逐片段内容合同。"""

    if reference_policy not in {"preserve", "translate-titles"}:
        raise ValueError(f"参考文献策略非法：{reference_policy}")
    segments = read_jsonl(segments_path)
    translations = read_jsonl(translations_path)
    expected = {str(row.get("id")): row for row in segments}
    actual = {str(row.get("id")): row for row in translations}
    if len(expected) != len(segments) or len(actual) != len(translations):
        raise ValueError("片段或译文包含重复 ID")
    if set(expected) != set(actual):
        missing = sorted(set(expected) - set(actual))
        unexpected = sorted(set(actual) - set(expected))
        raise ValueError(f"ID 集合不闭合：missing={missing}, unexpected={unexpected}")
    unknown_passthrough_ids = set(passthrough_segment_ids) - set(expected)
    if unknown_passthrough_ids:
        raise ValueError(f"透传映射包含未知片段 ID：{sorted(unknown_passthrough_ids)}")
    overlap = set(reference_segment_ids) & set(passthrough_segment_ids)
    if overlap:
        raise ValueError(f"参考文献与透传映射不能包含相同片段：{sorted(overlap)}")

    failures: dict[str, list[str]] = {}
    for sid, source_row in expected.items():
        source = str(source_row.get("source", ""))
        if sid != segment_id(source):
            raise ValueError(f"片段 ID 与规范化原文不一致：{sid}")
        target_row = actual[sid]
        if str(target_row.get("source", "")) != source:
            raise ValueError(f"译文记录的 source 与片段原文不一致：{sid}")
        target = str(target_row.get("target", ""))
        if sid in passthrough_segment_ids:
            errors = [] if target == source else ["人工透传片段必须与原文完全相同"]
        elif sid in reference_segment_ids and reference_policy == "preserve":
            errors = [] if target == source else ["preserve 策略要求参考文献原样保留"]
        elif sid in reference_segment_ids:
            errors = validate_translation(source, target, None)
        else:
            errors = validate_translation(source, target, domain)
        if errors:
            failures[sid] = errors
    if failures:
        raise ValueError(f"存在 {len(failures)} 个未通过门禁的片段：{failures!r}")
