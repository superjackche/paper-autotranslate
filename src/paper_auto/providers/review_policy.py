"""Three-layer scientific translation review policy (pre-glossary + risk-routed parallel semantic audit)."""
from __future__ import annotations

import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pymupdf as fitz

_MARKER_RE = re.compile(r"\{v\d+\}")
_URL_DOI_RE = re.compile(r"https?://\S+|10\.\d{4,9}/\S+", re.IGNORECASE)
_POLARITY_COMPARISON_RE = re.compile(
    r"\b(?:outperforms?|exceeds?|surpass(?:es|ed)?|degrades?|worsens?|deteriorat(?:es?|ed|ing)|"
    r"inferior|superior|lower\s+is\s+better|higher\s+is\s+better|"
    r"unlike|whereas|however|contrary|fails?\s+to|does\s+not|do\s+not|cannot|never|"
    r"instead\s+of|rather\s+than|respectively|conversely|vice\s+versa|"
    r"at\s+the\s+expense\s+of|trade-?off|"
    r"significantly\s+(?:higher|lower|better|worse|larger|smaller|faster|slower))\b",
    re.IGNORECASE,
)
_CORE_CLAIM_RE = re.compile(
    r"\b(?:abstract|conclusion|conclusions|theorem|lemma|proposition|corollary|"
    r"contribution|we\s+propose|we\s+demonstrate|we\s+show\s+that|our\s+method|"
    r"our\s+main|in\s+summary|we\s+prove|we\s+introduce)\b",
    re.IGNORECASE,
)
_EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z\-]*")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_EN_PROSE_RUN_RE = re.compile(r"(?:\b[a-z]{2,}\b\s+){5,}\b[a-z]{2,}\b")
_ACRONYM_RE = re.compile(r"\b[A-Z][A-Z0-9\-]{1,10}\b")
_HEADING_LINE_RE = re.compile(r"^(?:\d+(?:\.\d+)*\.?|[A-Z]\.)\s+[A-Z][^,]{2,70}$")


def semantic_review_mode(env_value: str | None = None) -> str:
    """Resolve semantic review mode: off | risk (default) | all."""
    raw = os.environ.get("PAPER_AUTO_SEMANTIC_REVIEW", "risk") if env_value is None else env_value
    norm = str(raw or "").strip().lower()
    if norm in {"0", "false", "no", "off", "none"}:
        return "off"
    if norm in {"all", "full", "1", "true", "yes"}:
        return "all"
    return "risk"


def score_segment_risk(
    source: str,
    target: str,
    *,
    section_hint: str = "",
    degraded: bool = False,
) -> tuple[int, list[str]]:
    """Pure deterministic risk scorer (0 API calls) to route high-risk segments to semantic audit."""
    src = str(source or "").strip()
    tgt = str(target or "").strip()
    if len(src) < 20 or not tgt:
        return 0, []
    score = 0
    reasons: list[str] = []
    if degraded:
        score += 3
        reasons.append("degraded_model")
    if _POLARITY_COMPARISON_RE.search(src):
        score += 3
        reasons.append("polarity_or_comparison")
    if _CORE_CLAIM_RE.search(section_hint) or _CORE_CLAIM_RE.search(src[:240]):
        score += 2
        reasons.append("core_claim_zone")
    clean_src = _URL_DOI_RE.sub("", _MARKER_RE.sub("", src))
    clean_tgt = _URL_DOI_RE.sub("", _MARKER_RE.sub("", tgt))
    en_words = len(_EN_WORD_RE.findall(clean_src))
    cjk_chars = len(_CJK_CHAR_RE.findall(clean_tgt))
    if en_words >= 10:
        ratio = cjk_chars / float(en_words)
        if ratio < 0.7 or ratio > 5.5:
            score += 2
            reasons.append("length_ratio_anomaly")
    if _EN_PROSE_RUN_RE.search(clean_tgt):
        score += 2
        reasons.append("untranslated_en_prose")
    return score, reasons


def select_semantic_review_items(
    items: list[dict[str, Any]],
    *,
    mode: str | None = None,
    max_items: int = 45,
) -> list[dict[str, Any]]:
    """Filter and prioritize translated segments according to the configured semantic review mode."""
    resolved_mode = semantic_review_mode(mode)
    if resolved_mode == "off" or not items:
        return []
    eligible = [
        item for item in items
        if item.get("target") and len(str(item.get("source") or "")) >= 20
    ]
    if resolved_mode == "all":
        return eligible
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, item in enumerate(eligible):
        score, _reasons = score_segment_risk(
            str(item.get("source") or ""),
            str(item.get("target") or ""),
            section_hint=str(item.get("section") or ""),
            degraded=bool(item.get("degraded")),
        )
        if score >= 2:
            scored.append((score, idx, item))
    scored.sort(key=lambda row: (-row[0], row[1]))
    top = scored[: max(1, max_items)]
    top.sort(key=lambda row: row[1])
    return [row[2] for row in top]


def run_semantic_review_batches(
    reviewer: Any,
    items: list[dict[str, Any]],
    *,
    mode: str | None = None,
    batch_size: int = 15,
    max_workers: int = 4,
    max_items: int = 45,
) -> dict[str, str]:
    """Run risk-routed semantic review batches concurrently with zero blocking on transient failure."""
    if reviewer is None or not hasattr(reviewer, "review_semantic_batch"):
        return {}
    selected = select_semantic_review_items(items, mode=mode, max_items=max_items)
    if not selected:
        return {}
    chunks = [
        [
            {"id": str(it["id"]), "source": str(it["source"]), "target": str(it["target"])}
            for it in selected[start : start + batch_size]
        ]
        for start in range(0, len(selected), batch_size)
    ]
    if len(chunks) == 1 or max_workers <= 1:
        try:
            return dict(reviewer.review_semantic_batch(chunks[0]) or {})
        except Exception:
            return {}
    patched: dict[str, str] = {}
    workers = min(max_workers, len(chunks))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(reviewer.review_semantic_batch, chunk) for chunk in chunks]
        for fut in futures:
            try:
                result = fut.result()
                if isinstance(result, dict):
                    patched.update(result)
            except Exception:
                continue
    return patched


def build_paper_glossary_excerpt(source_pdf: Path, *, max_chars: int = 3600) -> str:
    """Extract compact Title + Abstract + Section Headings + frequent acronyms (~800-1200 tokens)."""
    try:
        with fitz.open(source_pdf) as pdf:
            lead_pages = []
            for idx in range(min(2, len(pdf))):
                lead_pages.append(pdf[idx].get_text("text"))
            lead_text = "\n".join(lead_pages).strip()[:2200]
            headings: list[str] = []
            acronyms: Counter[str] = Counter()
            for page in pdf:
                text = page.get_text("text")
                for ac in _ACRONYM_RE.findall(text):
                    if len(ac) >= 2 and not ac.isdigit():
                        acronyms[ac] += 1
                for raw_line in text.splitlines():
                    line = " ".join(raw_line.split())
                    if _HEADING_LINE_RE.match(line) and line not in headings:
                        headings.append(line)
                        if len(headings) >= 30:
                            break
    except Exception:
        return ""
    top_acronyms = [tok for tok, count in acronyms.most_common(25) if count >= 2]
    parts = [
        "=== OPENING EXCERPT ===",
        lead_text,
    ]
    if headings:
        parts.extend(["", "=== SECTION HEADINGS ===", "\n".join(headings[:25])])
    if top_acronyms:
        parts.extend(["", "=== FREQUENT ACRONYMS ===", ", ".join(top_acronyms)])
    return "\n".join(parts)[:max_chars]


def extract_paper_glossary(
    source_pdf: Path,
    reviewer: Any,
    *,
    existing_glossary: dict[str, str] | None = None,
) -> dict[str, str]:
    """Layer 0: single lightweight pre-translation call to stabilize terminology across the whole paper."""
    if os.environ.get("PAPER_AUTO_PRE_GLOSSARY", "1").strip().lower() in {"0", "false", "no", "off"}:
        return {}
    if reviewer is None or not hasattr(reviewer, "extract_glossary"):
        return {}
    excerpt = build_paper_glossary_excerpt(source_pdf)
    if len(excerpt) < 80:
        return {}
    try:
        extracted = reviewer.extract_glossary(excerpt)
    except Exception:
        return {}
    if not isinstance(extracted, dict):
        return {}
    existing_lower = {k.casefold() for k in (existing_glossary or {})}
    cleaned: dict[str, str] = {}
    for raw_k, raw_v in extracted.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            continue
        k = raw_k.strip()
        v = raw_v.strip()
        if not k or not v or len(k) > 80 or len(v) > 80:
            continue
        if k.casefold() in existing_lower:
            continue
        cleaned[k] = v
        if len(cleaned) >= 30:
            break
    return cleaned
