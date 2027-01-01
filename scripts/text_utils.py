"""Chinese text normalization, noise cleaning, and smart boundary truncation utilities."""

from __future__ import annotations

import re

try:
    import zhconv
except ImportError:  # pragma: no cover - defensive fallback if optional dep missing
    zhconv = None

_WS_RE = re.compile(r"\s+")
_WP_POST_RE = re.compile(
    r"\s*The post\s+.+?\s+appeared first on\s+.+$",
    re.IGNORECASE,
)
_WP_TRUNC_RE = re.compile(
    r"\s*The post\s+[^\n]{0,60}…$",
    re.IGNORECASE,
)
_WIRE_CREDIT_AFTER_ZH_RE = re.compile(
    r"([。！？])\s*(?:The New York Times\b.*|"
    r"[A-Z][A-Za-z.\- ]{0,60}/(?:Reuters|Agence France-Presse|AFP|Associated Press|AP|"
    r"Getty Images|EPA|Bloomberg|Pool|Handout).*)$",
)
_RAW_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"'）)】\]，。；！？]+", re.IGNORECASE)


def to_simplified(text: str) -> str:
    """Convert Traditional Chinese characters/terms to Mainland Simplified Chinese."""
    if not text:
        return ""
    if zhconv is None or text.isascii():
        return text
    return zhconv.convert(text, "zh-cn")


def clean_summary_noise(text: str) -> str:
    """Strip RSS boilerplate, WordPress tails, and NYT/wire photo credits after sentences."""
    if not text:
        return ""
    cleaned = _WS_RE.sub(" ", text).strip()
    cleaned = _WP_POST_RE.sub("", cleaned).strip()
    cleaned = _WP_TRUNC_RE.sub("", cleaned).strip()
    cleaned = _WIRE_CREDIT_AFTER_ZH_RE.sub(r"\1", cleaned).strip()
    return cleaned


def strip_wechat_external_urls(text: str) -> str:
    """Remove raw http(s)/www external URLs from WeChat body text to stay platform-compliant."""
    if not text:
        return ""
    cleaned = _RAW_URL_RE.sub("", text)
    cleaned = re.sub(r"[（(\[]\s*[）)\]]", "", cleaned)
    return _WS_RE.sub(" ", cleaned).strip()


def smart_truncate(text: str, max_len: int) -> str:
    """Truncate text cleanly at sentence, clause, or word boundaries without chopping mid-word."""
    cleaned = _WS_RE.sub(" ", text or "").strip()
    if max_len <= 0:
        return ""
    if len(cleaned) <= max_len:
        return cleaned

    min_cut = max(1, int(max_len * 0.55))
    window_end = min(len(cleaned), max_len)

    # 1. Terminal sentence punctuation (complete sentence, no ellipsis needed)
    best_term = -1
    for i in range(window_end - 1, min_cut - 1, -1):
        ch = cleaned[i]
        if ch in "。！？":
            best_term = i + 1
            break
        if ch in ".!?" and i + 1 < len(cleaned) and cleaned[i + 1] == " ":
            best_term = i + 1
            break
    if best_term > 0:
        return cleaned[:best_term].rstrip()

    # 2. Clause punctuation (cut before separator, append ellipsis)
    clause_chars = "；，、："
    ascii_clause_chars = ";,:"
    search_end = min(len(cleaned), max_len - 1)
    best_clause = -1
    for i in range(search_end, min_cut - 1, -1):
        ch = cleaned[i]
        if ch in clause_chars:
            best_clause = i
            break
        if ch in ascii_clause_chars and i + 1 < len(cleaned) and cleaned[i + 1] == " ":
            best_clause = i
            break
    if best_clause >= min_cut:
        trimmed = cleaned[:best_clause].rstrip("。！？；;，,、：: \t\r\n")
        if trimmed:
            return trimmed + "…"

    # 3. Space boundary (prevents chopping English words mid-word)
    best_space = cleaned.rfind(" ", min_cut, search_end + 1)
    if best_space >= min_cut:
        trimmed = cleaned[:best_space].rstrip(".,;:!?-–— \t\r\n")
        if trimmed:
            return trimmed + "…"

    # 4. Fallback for dense unpunctuated CJK text
    return cleaned[: max_len - 1].rstrip() + "…"
