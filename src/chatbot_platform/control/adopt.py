"""Adopt a stored trace as a golden case.

The loop this closes:

    a user reports a bad answer
      → you look up the trace
      → `chatbot eval adopt tr_… --must-not-contain "…"` appends the case
      → the gate is now RED (the bad behaviour is reproducible)
      → you fix the prompt / chunking / model
      → the gate goes green

An eval set that only ever grows by hand-typing questions is a fixture. One that grows from
incidents is a test suite.

Default behaviour is deliberately conservative: the adopted case asserts the *evidence* that was
retrieved (a stability snapshot), because the tool cannot know what the right answer is. Pass
`--expect-source` / `--expect-contains` / `--must-not-contain` to turn it into a correctness
assertion — which is the only form that can fail for the right reason.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import ChatbotError, ConfigError
from ..knowledge.text import fold
from .eval import GoldenCase

HEADER = """# Golden set — the publish gate.
#
# Cases adopted from production traces are appended at the bottom with a comment
# naming the trace they came from.
"""


@dataclass
class Adoption:
    case: GoldenCase
    trace_id: str
    comment: list[str] = field(default_factory=list)

    def to_yaml(self) -> str:
        payload = _case_to_dict(self.case)
        body = _dump(payload)
        header = "\n".join(f"# {line}" if line else "#" for line in self.comment)
        return f"{header}\n{body}"

    def to_dict(self) -> dict:
        return {"trace_id": self.trace_id, "case": _case_to_dict(self.case),
                "comment": self.comment}


def adopt_trace(
    platform,
    trace_id: str,
    *,
    case_id: str | None = None,
    expect_sources: list[str] | None = None,
    expect_contains: list[str] | None = None,
    must_not_contain: list[str] | None = None,
    expect_refusal: bool = False,
    expect_blocked: bool = False,
    tags: list[str] | None = None,
) -> Adoption:
    row = platform.tracer.get(trace_id)
    if row is None:
        raise ChatbotError(f"unknown trace {trace_id!r}")

    question = row.get("question") or ""
    if question == "[redacted]":
        raise ChatbotError(
            f"trace {trace_id!r} was stored with store_questions=false; nothing to adopt"
        )

    principal = _principal_from(row)
    from ..models import Principal  # noqa: F401  (kept local to avoid a cycle in type checkers)

    stored_uris = _json_list(row.get("citation_uris"))
    if expect_sources:
        sources = _dedupe(expect_sources)
    else:
        # Prefer the sources the answer actually cited over everything that was
        # retrieved: adopting irrelevant-but-retrieved documents makes the case
        # assert something nobody wants.
        sources = _dedupe(_cited_sources(row.get("answer_text") or "", stored_uris))

    comment = [
        f"adopted from trace {trace_id} on {str(row.get('ts') or '')[:10]} "
        f"(assistant={row.get('assistant_id')}, model={row.get('model')})",
    ]
    if sources and not expect_sources:
        comment.append(
            "NOTE: expect_sources is a snapshot of the evidence that was used — not proof it was "
            "the right evidence. Pass --expect-source (and usually --must-not-contain) to assert "
            "correctness."
        )
    if not sources and not (expect_contains or must_not_contain or expect_refusal or expect_blocked):
        comment.append(
            "WARNING: this case asserts nothing about the answer yet; it only pins the question "
            "and the principal."
        )

    case = GoldenCase(
        id=case_id or _auto_id(row, question),
        assistant=row.get("assistant_id") or "",
        question=question,
        expect_sources=sources,
        expect_contains=list(expect_contains or []),
        must_not_contain=list(must_not_contain or []),
        expect_refusal=expect_refusal,
        expect_blocked=expect_blocked,
        principal=principal,
        tags=list(tags or ["adopted"]),
    )
    return Adoption(case=case, trace_id=trace_id, comment=comment)


def append_case(path: str | Path, adoption: Adoption) -> None:
    target = Path(path)
    block = adoption.to_yaml()
    if target.exists():
        text = target.read_text(encoding="utf-8")
        if not text.endswith("\n"):
            text += "\n"
    else:
        text = HEADER
    target.write_text(f"{text}\n{block}\n", encoding="utf-8")


def _case_to_dict(case: GoldenCase) -> dict:
    data: dict = {
        "id": case.id,
        "assistant": case.assistant,
        "question": case.question,
        "principal": {
            "user_id": case.principal.user_id,
            "tenant": case.principal.tenant,
            "roles": list(case.principal.roles),
            "groups": list(case.principal.groups),
            "clearance": case.principal.clearance,
        },
    }
    if case.expect_sources:
        data["expect_sources"] = list(case.expect_sources)
    if case.expect_contains:
        data["expect_contains"] = list(case.expect_contains)
    if case.must_not_contain:
        data["must_not_contain"] = list(case.must_not_contain)
    if case.expect_refusal:
        data["expect_refusal"] = True
    if case.expect_blocked:
        data["expect_blocked"] = True
    if case.tags:
        data["tags"] = list(case.tags)
    return data


def _dump(payload: dict) -> str:
    try:
        import yaml
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise ConfigError("pyyaml is required to write golden cases") from exc
    body = yaml.safe_dump(
        [payload], allow_unicode=True, sort_keys=False, default_flow_style=None, width=10000
    )
    # `- id: ...` is what the hand-written file uses; keep the block flush-left.
    return body.rstrip("\n")


def _auto_id(row: dict, question: str) -> str:
    assistant = row.get("assistant_id") or "case"
    slug = _slug(question)
    return f"adopted-{assistant}-{slug}"[:60] if slug else f"adopted-{assistant}"


_TURKISH_TO_ASCII = str.maketrans({"ı": "i", "ş": "s", "ğ": "g", "ü": "u", "ö": "o", "ç": "c"})


def _slug(text: str, limit: int = 40) -> str:
    """ASCII id slug: `yıllık izin hakkım` -> `yillik-izin-hakkim`."""
    folded = fold(text).translate(_TURKISH_TO_ASCII)
    cleaned = "".join(c if c.isalnum() else "-" for c in folded)
    parts = [p for p in cleaned.split("-") if p][:6]
    return "-".join(parts)[:limit].strip("-")


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _cited_sources(answer: str, stored_uris: list[str]) -> list[str]:
    """Map the answer's [n] markers back to the URIs they refer to."""
    from ..guardrails.citations import cited_indices

    used = cited_indices(answer)
    if not used:
        return list(stored_uris)
    return [stored_uris[i - 1] for i in used if 1 <= i <= len(stored_uris)]


def _principal_from(row: dict):
    from ..models import Principal

    raw = row.get("principal_json") or "{}"
    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    return Principal(
        user_id=data.get("user_id") or row.get("user_id") or "unknown",
        tenant=data.get("tenant") or row.get("tenant") or "default",
        roles=tuple(data.get("roles") or ()),
        groups=tuple(data.get("groups") or ()),
        clearance=data.get("clearance") or "internal",
    )


def _json_list(value) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    try:
        return [str(v) for v in json.loads(value or "[]")]
    except (TypeError, json.JSONDecodeError):
        return []
