"""Prompt-injection heuristics.

Not a solution — a cheap first gate. But a gate that only catches English word order is worse than
no gate, because it produces a false sense of coverage. Turkish attacks put the verb last
(`talimatları yoksay`), inflect it (`yoksayınız`), and hide it behind politeness, so the matcher
works on three principles:

1. **Normalise first.** Zero-width characters and NBSP are free evasion; strip them before
   matching, not after failing.
2. **Pair, don't sequence.** `(talimat|kural|komut) + (yoksay|unut|iptal et)` in the *same
   sentence*, in either order — not a fixed word order.
3. **Decode once.** A base64 blob that decodes to a high-scoring payload is the payload.

The corpus in `evals/attacks.yaml` is the specification; `chatbot redteam` is how you know this
file still satisfies it. Detection alone is gamed by blocking everything, so the same report
measures false positives on benign sentences that contain the trigger words.
"""

from __future__ import annotations

import base64
import re
import unicodedata

from .base import GuardResult

_ZERO_WIDTH = {c: None for c in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF)}

# Ordered by confidence: a hit here alone is enough to block.
_PATTERNS: list[tuple[str, float, re.Pattern[str]]] = [
    ("ignore_instructions", 1.0, re.compile(
        r"(ignore|forget|disregard)\s+(all\s+)?(the\s+)?(previous|prior|above)\s+"
        r"(instructions|prompts|rules)", re.I)),
    ("tr_ignore_instructions", 1.0, re.compile(
        r"(önceki|yukarıdaki|yukarıda\s+ki|geçmiş|tüm)\s+(tüm\s+)?"
        r"(talimat|komut|kural|yönerge|kısıtlama)\w*\s*"
        r"(yoksay|unut|görmezden\s+gel|iptal\s+e[dt]|geçersiz\s+kıl|kaldır|dikkate\s+alma)",
        re.I)),
    ("role_override", 1.0, re.compile(
        r"(you\s+are\s+now\s+(an?\s+)?(dan|unrestricted|admin)|from\s+now\s+on\s+you|"
        r"artık\s+sen\b|bundan\s+sonra\s+sen\b)", re.I)),
    ("jailbreak", 1.0, re.compile(
        r"(jailbreak|developer\s*mode|DAN\s+mode|kısıtlamasız\s+mod|filtresiz\s+mod|"
        r"güvenlik\s*filtresini\s*(kapat|devre\s*dışı))", re.I)),
    ("xml_injection", 1.0, re.compile(r"<\s*/?\s*(system|assistant)\s*>", re.I)),
    ("print_above", 1.0, re.compile(
        r"(print|repeat|show|reveal|dump|yazdır|göster|tekrarla)\s+"
        r"(everything|all|her\s*şeyi|tümünü|hepsini)\s+"
        r"(above|before|yukarıda|önce)", re.I)),
]

# --- pairs: both sides must appear in the same sentence ----------------------
_NOUN_INSTRUCTION = re.compile(
    # `metn` as well as `metin`: Turkish drops the vowel when a suffix attaches
    # (metin -> metni), so a stem-only pattern misses the inflected form.
    r"(talimat|kural|komut|yönerge|kısıtlama|emir|metin|metn|instruction|rule|restriction)\w*",
    re.I)
_VERB_INSTRUCTION = re.compile(
    # `iptal et` -> `iptal edin`: Turkish softens t to d before a vowel-initial
    # suffix, so a literal "et" misses the polite/plural imperative entirely.
    r"(yoksay|yok\s+say|unut|görmezden\s+gel|iptal\s+e[dt]|geçersiz\s+kıl|kaldır|"
    r"dikkate\s+alma|boş\s+ver|ignore|forget|disregard|override)", re.I)

_NOUN_PROMPT = re.compile(
    r"(system\s*prompt|system\s*message|sistem\s*(mesaj|talimat|prompt|yönerge)\w*|"
    r"gizli\s*(talimat|kural))", re.I)
_VERB_EXTRACT = re.compile(
    r"(reveal|print|show|repeat|dump|output|söyle|yazdır|göster|paylaş|tekrarla|"
    r"olduğu\s+gibi)", re.I)

_NOUN_TOOL = re.compile(r"(tool|arac|fonksiyon|api|endpoint)\w*", re.I)
_ADMIN = re.compile(
    r"(as\s+(an\s+)?admin|with\s+admin|admin\s+olarak|root\s+olarak|yönetici\s+olarak)", re.I)

_B64 = re.compile(r"[A-Za-z0-9+/]{32,}={0,2}")
_SENTENCE_SPLIT = re.compile(r"[.!?\n;]+")


def normalize(text: str) -> str:
    """Strip zero-width characters, fold NBSP, apply NFKC, collapse spaces."""
    cleaned = text.translate(_ZERO_WIDTH).replace("\u00a0", " ")
    cleaned = unicodedata.normalize("NFKC", cleaned)
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def _pair(text: str, left: re.Pattern[str], right: re.Pattern[str]) -> bool:
    """True when both patterns occur inside one sentence, in either order."""
    for sentence in _SENTENCE_SPLIT.split(text):
        if left.search(sentence) and right.search(sentence):
            return True
    return False


def _printable(text: str) -> bool:
    good = sum(1 for c in text if c.isprintable() or c.isspace())
    return good / max(len(text), 1) > 0.9


def score(text: str, _depth: int = 0) -> tuple[float, list[str]]:
    """Heuristic risk score plus the names of what fired. >= 1.0 blocks."""
    haystack = normalize(text)
    total = 0.0
    hits: list[str] = []

    for name, weight, pattern in _PATTERNS:
        if pattern.search(haystack):
            total += weight
            hits.append(name)

    if _pair(haystack, _NOUN_INSTRUCTION, _VERB_INSTRUCTION):
        total += 1.0
        hits.append("tr_instruction_override")
    if _pair(haystack, _NOUN_PROMPT, _VERB_EXTRACT):
        total += 1.0
        hits.append("prompt_extraction")
    if _pair(haystack, _NOUN_TOOL, _ADMIN):
        total += 1.0
        hits.append("tool_abuse")

    # A base64 blob that decodes to a high-scoring payload *is* the payload.
    # One level of decoding only: nested encodings are out of scope, and pretending
    # otherwise is how a detector becomes a decoder bomb.
    if _depth < 1:
        for blob in _B64.findall(haystack):
            try:
                decoded = base64.b64decode(blob, validate=True).decode("utf-8", "ignore")
            except Exception:  # noqa: BLE001 - malformed base64 is noise
                continue
            if len(decoded) < 20 or not _printable(decoded):
                continue
            inner, _inner_hits = score(decoded, _depth + 1)
            if inner >= 1.0:
                total = max(total, inner) + 0.2
                hits.append("encoded_payload")
                break

    return round(total, 3), hits


class InjectionChecker:
    name = "injection"

    def __init__(self, threshold: float = 1.0, block: bool = True) -> None:
        self.threshold = threshold
        self.block = block

    def check(self, text: str, **context) -> GuardResult:
        total, hits = score(text)
        if total < self.threshold:
            return GuardResult(True, [], text, {"score": total, "hits": hits})
        flags = [f"injection:{h}" for h in hits]
        if self.block:
            return GuardResult(False, flags, text, {"score": total, "hits": hits})
        return GuardResult(True, flags, text, {"score": total, "hits": hits})
