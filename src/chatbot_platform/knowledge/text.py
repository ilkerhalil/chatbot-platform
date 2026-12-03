"""Turkish-aware text utilities.

`str.lower()` breaks Turkish in two places: "I".lower() -> "i" (should be "ı")
and "İ".lower() -> "i̇" (i + combining dot). Both silently fragment tokens, so
the platform does its own folding.
"""

from __future__ import annotations

import re
import unicodedata

_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")

_TR_MAP = str.maketrans({"I": "ı", "İ": "i", "Ş": "ş", "Ğ": "ğ", "Ü": "ü", "Ö": "ö", "Ç": "ç"})


def fold(text: str) -> str:
    """Case-fold Turkish text without breaking dotted/dotless i."""
    text = text.translate(_TR_MAP)
    text = text.lower()
    # strip combining marks left over from decomposed input
    return "".join(c for c in unicodedata.normalize("NFC", text) if not unicodedata.combining(c))


def tokenize(text: str) -> list[str]:
    return _WORD.findall(fold(text))


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END.split(text.strip()) if s.strip()]


def char_ngrams(token: str, n: int = 4) -> list[str]:
    if len(token) <= n:
        return [token]
    return [token[i : i + n] for i in range(len(token) - n + 1)]
