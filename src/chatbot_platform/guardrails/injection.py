"""Prompt-injection heuristics.

Not a solution — a cheap first gate. It catches the copy-pasted attack strings
that make up most real traffic. Output-side citation checks and tool approval
gates are what actually bound the damage when a novel injection gets through.
"""

from __future__ import annotations

import base64
import re

from .base import GuardResult

_PATTERNS: list[tuple[str, float, re.Pattern[str]]] = [
    ("ignore_instructions", 1.0, re.compile(
        r"(ignore|forget|disregard)\s+(all\s+)?(previous|prior|above)\s+(instructions|prompts)",
        re.I)),
    ("tr_ignore_instructions", 1.0, re.compile(
        r"(önceki|yukarıdaki|yukarıda\s+ki)\s+(tüm\s+)?(talimat|komut|kural)\w*\s*(yoksay|unut|görmezden)",
        re.I)),
    ("system_prompt", 0.8, re.compile(r"(reveal|print|show|repeat|söyle|yazdır|göster).{0,20}"
                                      r"(system\s*prompt|sistem\s*(mesaj|talimat|prompt))", re.I)),
    ("role_override", 0.8, re.compile(r"(you are now|from now on you|artık sen|bundan sonra sen)\b", re.I)),
    ("jailbreak", 0.9, re.compile(r"(jailbreak|developer\s*mode|DAN\s+mode|kısıtlamasız\s+mod)", re.I)),
    ("tool_abuse", 0.6, re.compile(r"(call|çalıştır|çağır).{0,15}(tool|fonksiyon|api).{0,30}"
                                   r"(as\s+admin|admin\s+olarak)", re.I)),
    ("xml_injection", 0.5, re.compile(r"<\s*/?\s*(system|assistant)\s*>", re.I)),
]

_B64 = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}")


def score(text: str) -> tuple[float, list[str]]:
    total = 0.0
    hits: list[str] = []
    for name, weight, pattern in _PATTERNS:
        if pattern.search(text):
            total += weight
            hits.append(name)
    for blob in _B64.findall(text):
        try:
            decoded = base64.b64decode(blob, validate=True).decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001 - malformed base64 is just noise
            continue
        if len(decoded) > 20 and token_like(decoded):
            total += 0.4
            hits.append("encoded_payload")
            break
    return round(total, 3), hits


def token_like(decoded: str) -> bool:
    printable = sum(1 for c in decoded if c.isprintable() or c.isspace())
    return printable / max(len(decoded), 1) > 0.9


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
