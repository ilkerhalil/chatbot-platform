"""Citation and grounding checks.

The check that makes RAG auditable: every claim the answer makes must point at a
chunk the caller was actually allowed to see, and the answer must overlap its
cited sources lexically. Both are cheap and both catch the failure mode that
matters — a fluent answer with no source behind it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..models import Chunk, Citation
from .base import GuardResult

_MARK = re.compile(r"\[(\d{1,2})\]")
_STOP = set(
    "ve ile bir bu da de için gibi olarak olan olarak daha çok en ne mi mu her şey "
    "the a an of to in is are and or for on with that this".split()
)


def cited_indices(text: str) -> list[int]:
    return sorted({int(m) for m in _MARK.findall(text)})


def _tokens(text: str) -> set[str]:
    from ..knowledge.text import tokenize

    return {t for t in tokenize(text) if t not in _STOP and len(t) > 2}


@dataclass
class GroundingReport:
    coverage: float
    cited: list[int]
    unknown: list[int]
    ok: bool

    def to_dict(self) -> dict:
        return {"coverage": self.coverage, "cited": self.cited,
                "unknown": self.unknown, "ok": self.ok}


def grounding(answer: str, chunks: list[Chunk], citations: list[Citation]) -> GroundingReport:
    used = cited_indices(answer)
    valid = {c.index for c in citations}
    unknown = [i for i in used if i not in valid]
    by_index = {c.index: c for c in citations}
    referenced = [by_index[i] for i in used if i in by_index]
    answer_tokens = _tokens(answer)
    if not answer_tokens or not referenced:
        return GroundingReport(0.0, used, unknown, ok=not unknown and bool(used))
    source_tokens: set[str] = set()
    for cit in referenced:
        for chunk in chunks:
            if chunk.doc_id == cit.doc_id:
                source_tokens |= _tokens(chunk.text)
    coverage = len(answer_tokens & source_tokens) / len(answer_tokens)
    return GroundingReport(round(coverage, 4), used, unknown, ok=not unknown and bool(used))


class CitationChecker:
    name = "citations"

    def __init__(self, required: bool = True, min_coverage: float = 0.25, block: bool = False):
        self.required = required
        self.min_coverage = min_coverage
        self.block = block

    def check(self, text: str, citations: list[Citation] | None = None,
              chunks: list[Chunk] | None = None, **context) -> GuardResult:
        citations = citations or []
        chunks = chunks or []
        report = grounding(text, chunks, citations)
        flags: list[str] = []
        if report.unknown:
            flags.append("citation:unknown_ref")
        if not report.cited and citations:
            flags.append("citation:missing")
        if report.cited and report.coverage < self.min_coverage:
            flags.append("citation:low_grounding")

        blocking = bool(flags) and self.block and (
            self.required or "citation:unknown_ref" in flags
        )
        return GuardResult(not blocking, flags, text, report.to_dict())
