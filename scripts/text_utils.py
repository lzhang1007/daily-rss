"""Chinese text normalization utilities (Traditional -> Simplified)."""

from __future__ import annotations

try:
    import zhconv
except ImportError:  # pragma: no cover - defensive fallback if optional dep missing
    zhconv = None


def to_simplified(text: str) -> str:
    """Convert Traditional Chinese characters/terms to Mainland Simplified Chinese."""
    if not text:
        return ""
    if zhconv is None or text.isascii():
        return text
    return zhconv.convert(text, "zh-cn")
