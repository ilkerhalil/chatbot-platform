"""Channel adapter contract.

A channel only translates: transport in, engine call, transport out. Anything
that decides *what* the answer is belongs upstream — that is why adding Telegram
or Teams does not touch orchestration.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from ..models import Answer, Message, Principal


@dataclass
class Inbound:
    assistant_id: str
    text: str
    session_id: str = ""
    history: list[Message] = field(default_factory=list)


@dataclass
class Outbound:
    text: str
    answer: Answer

    def with_citations(self) -> str:
        if not self.answer.citations:
            return self.text
        lines = [self.text, "", "Kaynaklar:"]
        for cit in self.answer.citations:
            title = cit.title or cit.doc_id
            lines.append(f"[{cit.index}] {title} — {cit.source_uri}")
        return "\n".join(lines)


class Channel(ABC):
    name: str = "channel"

    def __init__(self, engine) -> None:
        self.engine = engine

    @abstractmethod
    def receive(self, payload: dict) -> Inbound:
        """Translate a transport payload into an Inbound."""

    def handle(self, inbound: Inbound, principal: Principal) -> Outbound:
        answer = self.engine.chat(
            inbound.assistant_id,
            inbound.text,
            principal,
            history=inbound.history,
        )
        return Outbound(text=answer.text, answer=answer)


class CliChannel(Channel):
    """Interactive/one-shot terminal channel."""

    name = "cli"

    def receive(self, payload: dict) -> Inbound:
        return Inbound(
            assistant_id=payload.get("assistant", ""),
            text=payload.get("text", ""),
            session_id=payload.get("session_id", ""),
        )
