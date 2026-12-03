"""Guardrail contract and pipeline.

Guardrails are a separate layer, not a prompt instruction: a prompt can be
argued with, a check cannot. Input guards run before retrieval (so a blocked
request never touches the index) and output guards run before the answer leaves
the platform.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class GuardResult:
    allowed: bool = True
    flags: list[str] = field(default_factory=list)
    text: str = ""
    details: dict = field(default_factory=dict)


class Guard(Protocol):
    name: str

    def check(self, text: str, **context) -> GuardResult: ...


class GuardrailPipeline:
    def __init__(self, guards: list[Guard] | None = None) -> None:
        self.guards = list(guards or [])

    def add(self, guard: Guard) -> GuardrailPipeline:
        self.guards.append(guard)
        return self

    def run(self, text: str, **context) -> GuardResult:
        """Run every guard. A blocking guard stops the chain."""
        flags: list[str] = []
        current = text
        details: dict = {}
        for guard in self.guards:
            result = guard.check(current, **context)
            flags.extend(result.flags)
            details[guard.name] = result.details
            if result.text:
                current = result.text
            if not result.allowed:
                return GuardResult(False, flags, current, details)
        return GuardResult(True, flags, current, details)
