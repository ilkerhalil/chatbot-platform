"""Replay: re-run a stored request and diff the behaviour.

This is what turns observability from a log into a debugger. A trace stores the
question, the principal, the retrieved chunk ids, the prompt hash and the exact
assistant configuration (by fingerprint). Replaying it answers three questions
that a dashboard cannot:

    "Would this answer differently under the new prompt?"
    "Are we retrieving the same evidence?"
    "Did the model change, or did the corpus?"

A replay is not a bypass: the pinned model still has to be reachable for the
effective data class, so you cannot A/B a restricted question onto a cloud model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..errors import ChatbotError, ConfigError
from ..models import Principal
from ..orchestration.prompts import build_messages  # noqa: F401  (re-exported for tests)
from .registry import AssistantConfig, load_assistant_file

_TOKEN_FLOOR = 0.0


@dataclass
class ReplayReport:
    trace_id: str
    assistant_id: str
    question: str
    before: dict[str, Any] = field(default_factory=dict)
    after: dict[str, Any] = field(default_factory=dict)
    config_source: str = "stored snapshot"

    # -- derived --------------------------------------------------------
    @property
    def same_prompt(self) -> bool:
        return (
            bool(self.before.get("prompt_hash"))
            and self.before.get("prompt_hash") == self.after.get("prompt_hash")
        )

    @property
    def chunk_overlap(self) -> float:
        a = set(self.before.get("chunk_ids") or [])
        b = set(self.after.get("chunk_ids") or [])
        if not a and not b:
            return 1.0
        return round(len(a & b) / len(a | b), 3)

    @property
    def answer_similarity(self) -> float:
        from ..knowledge.text import tokenize

        a = set(tokenize(self.before.get("answer_text") or ""))
        b = set(tokenize(self.after.get("answer_text") or ""))
        if not a and not b:
            return 1.0
        if not a or not b:
            return 0.0
        return round(len(a & b) / len(a | b), 3)

    @property
    def model_changed(self) -> bool:
        return self.before.get("model") != self.after.get("model")

    @property
    def stable(self) -> bool:
        return (
            self.same_prompt
            and self.chunk_overlap == 1.0
            and self.answer_similarity >= 0.9
            and not self.model_changed
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "assistant_id": self.assistant_id,
            "question": self.question,
            "config_source": self.config_source,
            "before": self.before,
            "after": self.after,
            "delta": {
                "same_prompt": self.same_prompt,
                "model_changed": self.model_changed,
                "chunk_overlap": self.chunk_overlap,
                "answer_similarity": self.answer_similarity,
                "stable": self.stable,
            },
        }

    def render(self) -> str:
        b, a = self.before, self.after
        lines = [
            f"replay {self.trace_id}   (assistant={self.assistant_id})",
            f"  question   {self.question[:90]}",
            f"  config     {self.config_source}",
            "",
            f"  model      {b.get('model')} → {a.get('model')}",
            f"  prompt     {b.get('prompt_hash') or '∅'} → {a.get('prompt_hash') or '∅'}"
            + ("   identical" if self.same_prompt else "   CHANGED"),
            f"  chunks     {b.get('retrieved')} → {a.get('retrieved')}"
            f"   overlap {self.chunk_overlap:.0%}",
            f"  answer     similarity {self.answer_similarity:.2f}",
            f"  flags      {', '.join(b.get('flags') or []) or '—'}"
            f"  →  {', '.join(a.get('flags') or []) or '—'}",
            f"  egress     {b.get('boundary') or '—'} ({b.get('egress_tokens', 0)} tok)"
            f"  →  {a.get('boundary') or '—'} ({a.get('egress_tokens', 0)} tok)",
            "",
            "verdict: " + ("SAME BEHAVIOUR" if self.stable else "BEHAVIOUR CHANGED"),
        ]
        return "\n".join(lines)


class Replayer:
    def __init__(self, platform) -> None:
        self.platform = platform

    def replay(
        self,
        trace_id: str,
        config: AssistantConfig | None = None,
        model: str | None = None,
        use_current_config: bool = False,
    ) -> ReplayReport:
        tracer = self.platform.tracer
        row = tracer.get(trace_id)
        if row is None:
            raise ChatbotError(f"unknown trace {trace_id!r}")

        principal = _principal_from(row)
        question = row["question"]
        if question == "[redacted]":
            raise ChatbotError(
                f"trace {trace_id!r} was stored with store_questions=false; nothing to replay"
            )

        source = "current config (as requested)"
        if config is not None:
            cfg: AssistantConfig | None = config
        elif use_current_config:
            cfg = None
        else:
            snapshot = tracer.load_config(row["assistant_fingerprint"])
            if snapshot is not None:
                cfg = AssistantConfig.from_dict(snapshot, source=f"snapshot {row['assistant_fingerprint']}")
                source = f"stored snapshot {row['assistant_fingerprint']}"
            else:
                cfg = None
                source = "current config (no snapshot stored)"

        answer = self.platform.engine.chat(
            row["assistant_id"],
            question,
            principal,
            config_override=cfg,
            model_override=model,
        )
        new_row = tracer.get(answer.trace_id) or {}
        return ReplayReport(
            trace_id=trace_id,
            assistant_id=row["assistant_id"],
            question=question,
            before=_select(row),
            after=_select(new_row),
            config_source=source,
        )


def load_replay_config(path: str) -> AssistantConfig:
    if not path:
        raise ConfigError("--against requires a path to an assistant YAML")
    return load_assistant_file(path)


def _principal_from(row: dict) -> Principal:
    raw = row.get("principal_json") or "{}"
    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    return Principal(
        user_id=data.get("user_id") or row.get("user_id") or "unknown",
        tenant=data.get("tenant") or row.get("tenant") or "default",
        roles=tuple(data.get("roles") or ()),
        groups=tuple(data.get("groups") or ()),
        clearance=data.get("clearance") or "internal",
    )


def _select(row: dict) -> dict:
    keys = (
        "ts", "model", "boundary", "prompt_hash", "chunk_ids", "retrieved",
        "answer_text", "flags", "egress_tokens", "egress_class", "latency_ms",
    )
    out: dict[str, Any] = {}
    for key in keys:
        value = row.get(key)
        if key == "chunk_ids" and isinstance(value, str):
            value = json.loads(value or "[]")
        if key == "flags" and isinstance(value, str):
            value = json.loads(value or "[]")
        out[key] = value
    return out
