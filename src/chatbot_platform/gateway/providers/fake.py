"""Deterministic offline client.

Why it exists: the eval gate and the test suite must run in CI with no API key,
no GPU and no network. A fake provider that can be scripted — including emitting
tool calls — is the difference between a CI that checks behaviour and one that
checks that mocks were called.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from ...models import Completion, Message, ToolCall, Usage
from ..pricing import cost_usd, estimate_tokens

_CITE = re.compile(r"^\[(\d+)\]\s*(.+)$", re.MULTILINE)
_CONTEXT_BLOCK = re.compile(r"^\[(\d+)\][^\n]*\n(.*?)(?=^\[\d+\]|\Z)", re.MULTILINE | re.DOTALL)


class FakeClient:
    """Scripted or heuristic completion source.

    script: list of `Completion` returned in order; when exhausted, heuristic
    mode takes over. Heuristic mode is good enough to exercise retrieval,
    citation and guardrail paths end to end.
    """

    def __init__(self, script: list[Completion] | None = None, latency_ms: float = 1.0) -> None:
        self.script = list(script or [])
        self.calls: list[dict[str, Any]] = []
        self.latency_ms = latency_ms

    # -- helpers --------------------------------------------------------
    def _heuristic(self, model: str, messages: list[Message], tools: list[dict] | None) -> Completion:
        user_msg = next((m.content for m in reversed(messages) if m.role == "user"), "")
        haystack = "\n".join(m.content for m in messages if m.role in ("system", "tool"))

        # 1. explicit tool request: "/tool name {json}"
        if tools and user_msg.startswith("/tool "):
            body = user_msg[len("/tool ") :].strip()
            name, _, raw = body.partition(" ")
            try:
                args = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                args = {"_raw": raw}
            return Completion(
                text="",
                model=model,
                usage=Usage(*self._tokens(messages, ""), 0.0),
                tool_calls=[ToolCall(name=name, arguments=args, call_id="call_fake_1")],
                finish_reason="tool_calls",
            )

        # 2. grounded answer from the context block
        blocks = _CONTEXT_BLOCK.findall(haystack)
        if blocks:
            first_marker, first_text = blocks[0]
            snippet = " ".join(first_text.split())[:320]
            text = f"{snippet} [{first_marker}]"
            if len(blocks) > 1:
                text += f" Ayrıca bkz. [{blocks[1][0]}]."
        else:
            text = "Bu bilgi kaynaklarda yok. (çevrimdışı demo sağlayıcısı)"

        inp, out = self._tokens(messages, text)
        return Completion(
            text=text,
            model=model,
            usage=Usage(inp, out, cost_usd(model, inp, out)),
            finish_reason="stop",
        )

    @staticmethod
    def _tokens(messages: list[Message], text: str) -> tuple[int, int]:
        return (
            sum(estimate_tokens(m.content) for m in messages),
            estimate_tokens(text),
        )

    # -- protocol -------------------------------------------------------
    def complete(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> Completion:
        started = time.perf_counter()
        self.calls.append(
            {
                "model": model,
                "messages": [m.to_dict() for m in messages],
                "tools": [t.get("function", {}).get("name") for t in (tools or [])],
            }
        )
        if self.script:
            completion = self.script.pop(0)
        else:
            completion = self._heuristic(model, messages, tools)
        completion.latency_ms = round((time.perf_counter() - started) * 1000 + self.latency_ms, 2)
        return completion
