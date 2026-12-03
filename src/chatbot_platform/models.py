"""Domain models shared by every layer.

Kept dependency-free (stdlib dataclasses) so the engine can run anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Ordered by sensitivity. A principal or model may only touch a class at or
# below its own rank.
DATA_CLASSES: tuple[str, ...] = ("public", "internal", "restricted")
_CLASS_RANK = {name: i for i, name in enumerate(DATA_CLASSES)}


def class_rank(value: str) -> int:
    """Rank of a data class; unknown values are treated as 'internal'."""
    return _CLASS_RANK.get(value, _CLASS_RANK["internal"])


def is_allowed(principal_clearance: str, data_class: str) -> bool:
    return class_rank(principal_clearance) >= class_rank(data_class)


@dataclass(frozen=True)
class Principal:
    """Authenticated caller, as resolved by the identity layer."""

    user_id: str
    tenant: str = "default"
    roles: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    clearance: str = "internal"

    def has_role(self, *roles: str) -> bool:
        return any(r in self.roles for r in roles)

    def in_group(self, *groups: str) -> bool:
        return any(g in self.groups for g in groups)


@dataclass
class Message:
    role: str  # system | user | assistant | tool
    content: str
    name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.name:
            out["name"] = self.name
        return out


@dataclass
class Chunk:
    """A retrievable unit. `acl_groups` empty means visible to every principal."""
    chunk_id: str
    doc_id: str
    text: str
    source_uri: str
    data_class: str = "internal"
    acl_groups: tuple[str, ...] = ()
    title: str = ""
    embedding: tuple[float, ...] = ()
    score: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def is_visible_to(self, principal: Principal) -> bool:
        if not is_allowed(principal.clearance, self.data_class):
            return False
        return not self.acl_groups or any(g in principal.groups for g in self.acl_groups)


@dataclass(frozen=True)
class Citation:
    index: int
    doc_id: str
    source_uri: str
    title: str = ""


@dataclass
class Document:
    """A source document as emitted by a connector, before chunking."""

    doc_id: str
    source_uri: str
    text: str
    title: str = ""
    data_class: str = "internal"
    acl_groups: tuple[str, ...] = ()
    source: str = "filesystem"
    updated_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]
    call_id: str = ""


@dataclass
class ToolResult:
    call_id: str
    name: str
    ok: bool
    output: Any = None
    error: str = ""
    requires_approval: bool = False
    approval_id: str = ""


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: Usage) -> Usage:
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            round(self.cost_usd + other.cost_usd, 8),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
        }


@dataclass
class Completion:
    text: str
    model: str
    usage: Usage = field(default_factory=Usage)
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    latency_ms: float = 0.0


@dataclass
class Answer:
    """What the channel adapter hands back to the caller."""

    text: str
    assistant_id: str
    model: str
    trace_id: str
    citations: list[Citation] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    guard_flags: list[str] = field(default_factory=list)
    pending_approval: dict[str, Any] | None = None
    retrieved: int = 0
    route_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "assistant_id": self.assistant_id,
            "model": self.model,
            "trace_id": self.trace_id,
            "citations": [
                {"index": c.index, "doc_id": c.doc_id, "source_uri": c.source_uri, "title": c.title}
                for c in self.citations
            ],
            "usage": self.usage.to_dict(),
            "guard_flags": self.guard_flags,
            "pending_approval": self.pending_approval,
            "retrieved": self.retrieved,
            "route_reason": self.route_reason,
        }
