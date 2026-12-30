"""Deterministic scientific-content checks shared by IR QA and publication gates."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable

SUPERSCRIPT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
# Do not treat an identifier hyphen (e.g. Llama2-7B, GLM-4.5V) as a minus sign,
# and do not extract numbers immediately after letters/underscores/dots (e.g. A.10).
NUMBER = r"(?<![A-Za-z0-9_.])(?:(?<![A-Za-z0-9_}-])[+-])?(?:\d{1,3}(?:(?:,[ \t]*0\d{2}|[, ]\d{3}))+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?"
_UNIT_EN = (
    r"ms|µs|μs|ns|kHz|MHz|GHz|Hz|"
    r"mV|kV|V|mA|A|kW|MW|W|kJ|J|keV|MeV|GeV|eV|kPa|MPa|Pa|mbar|bar|"
    r"cm|mm|µm|μm|nm|km|m|kg|mg|g|t|K|°C|℃|°F|℉|mmol|mol|mL|µL|μL|L|"
    r"bits?|bytes?|KB|MB|GB|TB|B|samples?|epochs?|tokens?|s"
)
_UNIT_ZH = (
    r"毫秒|微秒|纳秒|秒钟|秒|"
    r"千赫兹|兆赫兹|吉赫兹|赫兹|"
    r"千伏|毫伏|伏特|毫安|安培|千瓦|兆瓦|瓦特|千焦|焦耳|"
    r"厘米|毫米|微米|纳米|千米|公里|米|"
    r"千克|公斤|毫克|"
    r"摄氏度|华氏度|"
    r"比特|字节|词元|令牌|标记|样本|样例|示例|轮次|周期|轮|词"
)
QUANTITY_RE = re.compile(
    rf"(?P<number>{NUMBER})(?P<sep>\s*(?:[个条份组]\s*)?)(?P<unit>(?:{_UNIT_EN}|{_UNIT_ZH}))"
    rf"(?![A-Za-z0-9µμ])"
)
_UNIT_CANON = {
    "秒": "s", "秒钟": "s",
    "毫秒": "ms", "微秒": "µs", "纳秒": "ns",
    "赫兹": "Hz", "千赫兹": "kHz", "兆赫兹": "MHz", "吉赫兹": "GHz",
    "伏特": "V", "毫伏": "mV", "千伏": "kV",
    "安培": "A", "毫安": "mA",
    "瓦特": "W", "千瓦": "kW", "兆瓦": "MW",
    "焦耳": "J", "千焦": "kJ",
    "米": "m", "厘米": "cm", "毫米": "mm", "微米": "µm", "纳米": "nm", "千米": "km", "公里": "km",
    "千克": "kg", "公斤": "kg", "毫克": "mg",
    "℃": "°C", "摄氏度": "°C", "℉": "°F", "华氏度": "°F",
    "bit": "bits", "bits": "bits", "比特": "bits",
    "byte": "bytes", "bytes": "bytes", "字节": "bytes",
    "token": "tokens", "tokens": "tokens", "词元": "tokens", "令牌": "tokens", "标记": "tokens", "词": "tokens",
    "sample": "samples", "samples": "samples", "样本": "samples", "样例": "samples", "示例": "samples",
    "epoch": "epochs", "epochs": "epochs", "轮": "epochs", "轮次": "epochs", "周期": "epochs",
}
_COUNTABLE_UNITS = {
    "tokens": ("词元", "令牌", "标记", "词", "token", "Token"),
    "samples": ("次采样", "样本", "样例", "示例", "条", "sample", "Sample"),
    "epochs": ("轮", "周期", "epoch", "Epoch"),
}
_NUM_TOKEN_RE = re.compile(rf"(?P<number>{NUMBER})(?![A-Za-z0-9_.])")
URL_RE = re.compile(r"https?://[^\s<>\[\]{}\"']+|www\.[^\s<>\[\]{}\"']+", re.I)
DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s<>\[\]{}\"']+", re.I)
# Trailing punctuation that belongs to the sentence, not to the URL or DOI.
# Chinese punctuation has to be stripped too: a translated sentence ends with
# 。or ，and the pattern below would otherwise swallow it into the literal.
_TRAILING_PUNCTUATION = ".,;)]}。，、；：）】」』”’！？\"'"
# A URL or DOI that keeps going in the target is a different literal.
# A dot only continues a URL/DOI when followed by another URL-body character,
# not when followed by sentence whitespace, CJK, or ellipsis ("...").
_LITERAL_CONTINUATION_BODY = re.compile(r"[A-Za-z0-9/_?=&%#~+\-]")
PLACEHOLDER_RE = re.compile(r"\{v\d+\}|\{\{?\s*[A-Za-z_][A-Za-z0-9_]*\s*\}?\}|\[\[[^\]]+\]\]")
FORMULA_RE = re.compile(r"(?:\$[^$\n]+\$|\\\[[^\n]*?\\\]|\\\([^\n]*?\\\))")
# paper-v5 runtime-guards v1: scientific
_BRACE_TOKEN_RE = re.compile(r"\{[^{}\n]{1,160}\}")
_BRACE_MATH_RE = re.compile(r"[0-9=+*/^_|<>≤≥∈∉−~:,.;()\[\]{}′]")
_TEMPLATE_VARIABLE_RE = re.compile(r"\$\{v\d+\}")


def _strip_url_trailing(value: str) -> str:
    value = value.rstrip(_TRAILING_PUNCTUATION)
    if value.endswith("?") and "?" not in value[:-1]:
        value = value[:-1]
    return value


def literal_present(value: str, target: str) -> bool:
    """True when ``value`` occurs in ``target`` without being extended there.

    Extraction is not reliable enough to compare sets: a translated sentence
    glues the literal to its own punctuation or to the next URL, so the
    extracted target literal no longer equals the source one. Requiring the
    source literal itself to appear, and refusing a match that runs straight on
    into URL characters, still catches a dropped or rewritten address.
    """
    if not value:
        return False
    start = 0
    while True:
        index = target.find(value, start)
        if index < 0:
            return False
        tail = target[index + len(value):]
        if not tail:
            return True
        if tail[0] in {".", "?"}:
            if len(tail) == 1 or not _LITERAL_CONTINUATION_BODY.match(tail[1]):
                return True
        elif not _LITERAL_CONTINUATION_BODY.match(tail[0]):
            return True
        start = index + 1


def normalize_number(value: str) -> str:
    value = re.sub(r"[,\s]+", "", value).replace("−", "-")
    if "e" in value.lower():
        mantissa, exponent = re.split("[eE]", value)
        return f"{float(mantissa):.12g}e{int(exponent):+d}"
    if "." in value:
        integer, fraction = value.split(".", 1)
        fraction = fraction.rstrip("0")
        return (integer.lstrip("+").lstrip("0") or "0") + (("." + fraction) if fraction else "")
    return value.lstrip("+").lstrip("0") or "0"


def normalize_unit(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).replace("μ", "µ").replace("Å", "Å")
    value = value.translate(SUPERSCRIPT)
    return _UNIT_CANON.get(value, value)


@dataclass
class ScientificReport:
    expected: int
    matched: int
    errors: list[str] = field(default_factory=list)
    quantities: list[dict] = field(default_factory=list)
    formulas: int = 0
    placeholders: int = 0
    urls: int = 0

    def as_dict(self) -> dict:
        return {
            "expected": self.expected,
            "matched": self.matched,
            "errors": self.errors,
            "quantities": self.quantities,
            "formulas": self.formulas,
            "placeholders": self.placeholders,
            "urls": self.urls,
        }


def quantities(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for match in QUANTITY_RE.finditer(text):
        unit = match.group("unit")
        sep = match.group("sep")
        raw_num = match.group("number")
        after = text[match.end():]
        if unit == "s" and not sep and re.fullmatch(r"(?:1[5-9]|20)\d0", raw_num):
            continue
        # Possessive ages ("in his 30s") are decades of life, not seconds.
        if (unit == "s" and not sep
                and re.search(r"\b(?:his|her|their|our|your|my|one['’]s)\s+$",
                              text[:match.start()], re.I)):
            continue
        # A matrix power followed by W is not a wattage.
        if unit == "W" and re.search(r"D[−-]1/$", text[:match.start()]) and raw_num == "2":
            continue
        if unit == "A":
            if after.startswith(".") and len(after) > 1 and after[1].isdigit():
                continue
            if sep and re.match(r"^\s+[A-Za-z]", after):
                continue
            # Footnote superscript glued to English article "A", e.g. "1A similar..." or "... 2A demo..."
            before = text[:match.start()]
            if (not sep and raw_num.isdigit() and 1 <= int(raw_num) <= 99
                    and (not before.strip() or re.search(r'[.!?]["”’)\]]?\s+$', before))
                    and re.match(r"^\s+[a-z]{2,}\b", after)):
                continue
        if unit == "B" and after.startswith(".") and len(after) > 1 and after[1].isdigit():
            continue
        out.append((normalize_number(raw_num), normalize_unit(unit)))
    return out


def _is_currency_dollar_span(formula: str) -> bool:
    if not (formula.startswith("$") and formula.endswith("$") and len(formula) >= 3):
        return False
    inner = formula[1:-1].strip()
    # Currency amount followed by English prose before a second currency $ sign, e.g. "$0.10 against a $"
    if re.match(r"^\d[\d,.]*\s+[A-Za-z]", inner):
        return True
    # Currency range or ratio between two $ amounts, e.g. "$1-$", "$0.38 / $", "$0{v3}08-$"
    if re.fullmatch(r"\d[\d,.]*(?:\{v\d+\}\d*)?\s*[-–—/,]\s*", inner):
        return True
    # DSL / code variable prefixes like "tool:$A -> * -> tool:$B" (plain identifier + ":")
    if not re.search(r"[\\^_{}]", inner) and re.search(r"(?:^|\s)[A-Za-z_]{2,}:$", inner):
        return True
    # Multi-word English prose with no TeX/math operators between two $ signs
    if len(re.findall(r"[A-Za-z]{2,}", inner)) >= 3 and not re.search(r"[\\^_=<>{}]", inner):
        return True
    return False


def protected_formulas(text: str) -> list[str]:
    # Template variables such as ${v0} are literal placeholders, not opening
    # and closing math delimiters. Mask them at equal length before scanning.
    masked = _TEMPLATE_VARIABLE_RE.sub(
        lambda match: "\ue000" * len(match.group()), text)
    formulas = []
    for match in FORMULA_RE.finditer(masked):
        formula = text[match.start():match.end()]
        if not _is_currency_dollar_span(formula):
            formulas.append(formula.replace(" ", ""))
    return formulas


def check_scientific(source: str, target: str, *, protected: Iterable[str] = ()) -> ScientificReport:
    """Compare source quantities and protected tokens against a translated segment.

    Numbers without units are deliberately not counted: prose numbering and list
    markers are frequently legitimately localized. Literal TeX formulas in the
    source and explicit protected layout objects are both checked against the
    translation; missing protected-object evidence never waives the literal check.
    """
    # Recover grouped digits split by PDF extraction, and model sizes adjacent to LLM/PM.
    def quantity_text(value: str, *, target_context: bool = False) -> str:
        value = re.sub(r"(?<=\d),[ \t]+(?=\d{3}\s+(?:samples?|tokens?)\b)", ",", value)
        value = re.sub(r"(?<=[a-z])(?=\d{1,3},\d{3}\s+(?:samples?|tokens?)\b)", " ", value)
        value = re.sub(r"(?<=\d)B(?=(?:LLM|PM)(?![A-Za-z]))", "B ", value)
        if target_context:
            # A translated model size may be glued to the following word
            # ("52Bcontext"); separate the B suffix to parse the same quantity.
            value = re.sub(r"(?<=\d)B(?=[a-z])", "B ", value)
        return value

    source_numbers = quantity_text(source)
    target_numbers_text = quantity_text(target, target_context=True)
    expected_pairs = quantities(source_numbers)
    actual_pairs = quantities(target_numbers_text)
    remaining = list(actual_pairs)
    target_numbers = [normalize_number(m.group("number")) for m in _NUM_TOKEN_RE.finditer(target_numbers_text)]
    target_yi = [
        normalize_number(m.group("number"))
        for m in re.finditer(rf"(?P<number>{NUMBER})\s*亿", target)
    ]
    matched = 0
    errors: list[str] = []
    for pair in expected_pairs:
        num, unit = pair
        if pair in remaining:
            remaining.remove(pair)
            if num in target_numbers:
                target_numbers.remove(num)
            matched += 1
        elif (
            unit in _COUNTABLE_UNITS
            and num in target_numbers
            and any(kw in target for kw in _COUNTABLE_UNITS[unit])
        ):
            target_numbers.remove(num)
            matched += 1
        elif unit == "B" and re.search(
            rf"(?<![A-Za-z0-9_.]){re.escape(num)}B(?![A-Za-z0-9µμ])",
            re.sub(r"(?<=\d),(?=\d{3}\b)", "", source),
        ):
            yi_value = None
            try:
                yi_value = normalize_number(format(Decimal(num) * 10, "f"))
            except (InvalidOperation, ValueError):
                yi_value = None
            if yi_value and yi_value in target_yi:
                target_yi.remove(yi_value)
                matched += 1
            else:
                errors.append(f"quantity_mismatch:{num} {unit}")
        else:
            errors.append(f"quantity_mismatch:{num} {unit}")
    def _normalize_placeholder(token: str) -> str:
        if (token.startswith("{") and token.endswith("}")
                and not token.startswith("{{") and "{" not in token[1:-1]):
            inner = token[1:-1].strip()
            # PDF CID artifacts such as (cid:96) are extraction noise, not
            # part of the inline token identity.
            inner = re.sub(r"\(cid:\d+\)", "", inner)
            compact = re.sub(r"[\s,()]+", "", inner)
            if compact and re.search(r"[A-Za-z0-9\u3400-\u9fff]", compact):
                return "{" + compact + "}"
        return re.sub(r"\s+}", "}", token)

    def _brace_tokens(value: str) -> list[str]:
        tokens = []
        for token in _BRACE_TOKEN_RE.findall(value):
            inner = token[1:-1].strip()
            compact = re.sub(r"\s+", "", inner)
            if not compact:
                continue
            # Pseudocode comments like ``{Attack detected}`` are prose and
            # legitimately translate; protect only math/identifier-like braces
            # whose whitespace/punctuation differs across extraction engines.
            if (_BRACE_MATH_RE.search(inner)
                    or (len(compact) <= 4 and not re.search(r"[\u3400-\u9fff]", compact))):
                tokens.append(token)
        return tokens

    def placeholders(value: str) -> list[str]:
        # BabelDOC uses mathematical italic glyphs for inline identifiers.
        value = re.sub(r"[\U0001D400-\U0001D7FF]", lambda m: unicodedata.normalize("NFKC", m[0]), value)
        value = unicodedata.normalize("NFKC", value)
        tokens = dict.fromkeys(
            PLACEHOLDER_RE.findall(value) + _brace_tokens(value))
        return [_normalize_placeholder(token) for token in tokens]

    source_placeholders = placeholders(source)
    target_placeholders = placeholders(target)
    for placeholder in source_placeholders:
        if placeholder not in target_placeholders:
            errors.append(f"placeholder_missing:{placeholder}")
    for placeholder in target_placeholders:
        if placeholder not in source_placeholders:
            errors.append(f"placeholder_changed:{placeholder}")
    source_urls = {_strip_url_trailing(match) for match in URL_RE.findall(source)}
    for value in source_urls:
        if not literal_present(value, target):
            errors.append(f"url_missing:{value}")
    source_dois = {match.rstrip(_TRAILING_PUNCTUATION) for match in DOI_RE.findall(source)}
    for value in source_dois:
        if not literal_present(value, target):
            errors.append(f"doi_missing:{value}")
    # A quoted currency amount and a string argument are not paired math delimiters.
    currency = re.compile(r"\$\d+(?:\.\d+)?(?=[”’])")
    formulas = protected_formulas(currency.sub("", source))
    placeholders_usd = currency.findall(source)
    if placeholders_usd:
        available = re.findall(r"\$\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*美元", target)
        amounts = [amount.strip("$美元 ") for amount in available]
        for amount in placeholders_usd:
            if amount[1:] in amounts:
                amounts.remove(amount[1:])
            else:
                errors.append("currency_changed")
    # Unpaired template variables can have translated prose between them.
    variables = re.compile(r"\$[A-Z]\d*(?![a-zA-Z0-9])")
    if any(re.fullmatch(r"\$[A-Z]\d*with\$", f) for f in formulas):
        if variables.findall(source) != variables.findall(target):
            errors.append("variable_changed")
        formulas = [f for f in formulas if not re.fullmatch(r"\$[A-Z]\d*with\$", f)]
    protected_items = tuple(protected)
    normalized_target = target.replace(" ", "")
    for formula in formulas:
        if formula not in normalized_target:
            errors.append("formula_changed")
    for formula in protected_items:
        value = formula.get("text") if isinstance(formula, dict) else formula
        if not isinstance(value, str) or value.replace(" ", "") not in normalized_target:
            errors.append("formula_changed")
    return ScientificReport(
        expected=len(expected_pairs),
        matched=matched,
        errors=errors,
        quantities=[{"value": value, "unit": unit} for value, unit in expected_pairs],
        formulas=len(formulas) + len(protected_items),
        placeholders=len(source_placeholders),
        urls=len(source_urls) + len(source_dois),
    )
