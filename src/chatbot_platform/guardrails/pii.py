"""PII detection and redaction.

Regex + checksum, no model. A model-based NER pass belongs beside this (it catches
names and addresses), but the deterministic layer is what runs on every request
because it has bounded latency and an auditable rule set.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .base import GuardResult

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]{2,}\b")
_PHONE_TR = re.compile(r"(?<!\d)(?:\+90|0)?\s?\(?5\d{2}\)?[\s.-]?\d{3}[\s.-]?\d{2}[\s.-]?\d{2}(?!\d)")
_PHONE_INTL = re.compile(r"\+\d{1,3}[\s.-]?\d{2,4}[\s.-]?\d{3,4}[\s.-]?\d{2,4}")
_TCKN = re.compile(r"(?<!\d)[1-9]\d{10}(?!\d)")
_IBAN_TR = re.compile(r"\bTR\d{2}[\s]?(?:\d{4}[\s]?){5}\d{2}\b", re.IGNORECASE)
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")

KINDS = ("email", "phone", "national_id", "iban", "card")


@dataclass(frozen=True)
class PIIMatch:
    kind: str
    value: str
    start: int
    end: int

    def masked(self) -> str:
        keep = 2 if len(self.value) > 4 else 0
        return self.value[:keep] + "*" * max(3, len(self.value) - keep)


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _tckn_ok(value: str) -> bool:
    if len(value) != 11 or value[0] == "0":
        return False
    d = [int(c) for c in value]
    odd = sum(d[0:9:2])
    even = sum(d[1:9:2])
    if (odd * 7 - even) % 10 != d[9]:
        return False
    return sum(d[:10]) % 10 == d[10]


def find_pii(text: str) -> list[PIIMatch]:
    found: list[PIIMatch] = []
    for m in _EMAIL.finditer(text):
        found.append(PIIMatch("email", m.group(), m.start(), m.end()))
    for m in _IBAN_TR.finditer(text):
        found.append(PIIMatch("iban", m.group(), m.start(), m.end()))
    for m in _PHONE_TR.finditer(text):
        found.append(PIIMatch("phone", m.group(), m.start(), m.end()))
    for m in _PHONE_INTL.finditer(text):
        found.append(PIIMatch("phone", m.group(), m.start(), m.end()))
    for m in _TCKN.finditer(text):
        if _tckn_ok(m.group()):
            found.append(PIIMatch("national_id", m.group(), m.start(), m.end()))
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            found.append(PIIMatch("card", m.group(), m.start(), m.end()))
    # de-duplicate overlapping matches, longest first
    found.sort(key=lambda p: (p.start, -(p.end - p.start)))
    result: list[PIIMatch] = []
    cursor = -1
    for match in found:
        if match.start >= cursor:
            result.append(match)
            cursor = match.end
    return result


def redact(text: str) -> tuple[str, list[str]]:
    matches = find_pii(text)
    if not matches:
        return text, []
    out = []
    cursor = 0
    for match in matches:
        out.append(text[cursor : match.start])
        out.append(f"[{match.kind.upper()}_REDACTED]")
        cursor = match.end
    out.append(text[cursor:])
    return "".join(out), [m.kind for m in matches]


class PIIChecker:
    """Blocks or redacts depending on the assistant policy."""

    name = "pii"

    def __init__(self, mode: str = "redact") -> None:
        if mode not in {"redact", "block", "off"}:
            raise ValueError("mode must be redact|block|off")
        self.mode = mode

    def check(self, text: str, **context) -> GuardResult:
        if self.mode == "off":
            return GuardResult(True, [], text)
        masked, kinds = redact(text)
        if not kinds:
            return GuardResult(True, [], text)
        flags = [f"pii:{k}" for k in sorted(set(kinds))]
        if self.mode == "block":
            return GuardResult(False, flags, masked, {"count": len(kinds)})
        return GuardResult(True, flags, masked, {"count": len(kinds)})
