"""Orchestration: the request path, in one readable function.

Deliberate non-goals: no agent framework, no graph DSL. The control flow here is
~150 lines and every branch is a policy decision that someone will have to audit.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass
from typing import Any

from ..actions.approval import ApprovalStore
from ..actions.registry import ToolRegistry
from ..control.observability import Tracer
from ..control.registry import AssistantConfig, AssistantRegistry
from ..errors import ChatbotError, ConfigError, GatewayRetry, GuardrailBlocked
from ..gateway.client import EndpointPool, GatewayError
from ..gateway.pricing import estimate_tokens
from ..gateway.quota import QuotaStore
from ..gateway.router import Router
from ..guardrails.base import GuardrailPipeline
from ..guardrails.citations import CitationChecker
from ..guardrails.injection import InjectionChecker
from ..guardrails.pii import PIIChecker, find_pii
from ..models import Answer, Chunk, Message, Principal, ToolCall, Usage, class_rank
from .prompts import build_messages

MAX_TOOL_ITERATIONS = 3


@dataclass
class ChatEngine:
    assistants: AssistantRegistry
    router: Router
    endpoints: EndpointPool
    retriever: Any | None = None
    tools: ToolRegistry | None = None
    approvals: ApprovalStore | None = None
    quota: QuotaStore | None = None
    tracer: Tracer | None = None
    max_tool_iterations: int = MAX_TOOL_ITERATIONS

    # ------------------------------------------------------------------ api
    def chat(
        self,
        assistant_id: str,
        message: str,
        principal: Principal,
        history: list[Message] | None = None,
        config_override: AssistantConfig | None = None,
        model_override: str | None = None,
    ) -> Answer:
        """Run one request.

        `config_override` and `model_override` exist for replay/A-B runs. They are
        not a bypass: a pinned model still has to be reachable for the effective
        data class, so a replay cannot widen the boundary it is replaying.
        """
        cfg = config_override if config_override is not None else self.assistants.get(assistant_id)
        if not cfg.enabled:
            raise ConfigError(f"assistant {assistant_id!r} is disabled")

        if self.tracer is not None:
            # Store the exact configuration so this trace stays explainable and
            # replayable after the YAML has moved on.
            self.tracer.save_config(cfg.fingerprint(), cfg.id, cfg.to_dict())

        trace_id = f"tr_{uuid.uuid4().hex[:12]}"
        started = time.perf_counter()
        flags: list[str] = []
        usage = Usage()
        retrieved: list[Chunk] = []
        model_name = ""
        route_reason = ""

        # 1. input guardrails — a blocked request never touches the index
        input_pipeline = GuardrailPipeline()
        if cfg.guardrails.block_injection:
            input_pipeline.add(InjectionChecker(threshold=1.0, block=True))
        guard = input_pipeline.run(message)
        if not guard.allowed:
            self._trace(trace_id, cfg, principal, message, "", [], flags=guard.flags,
                        error="blocked:input")
            raise GuardrailBlocked("input rejected by guardrails", guard.flags)
        flags.extend(guard.flags)
        if find_pii(message):
            flags.append("pii_in_input")  # flagged for audit, not stripped from the prompt

        # 2. retrieval (ACL enforced inside the store query)
        if cfg.knowledge.enabled and self.retriever is not None:
            retrieved = self.retriever.query(
                message,
                principal,
                k=cfg.knowledge.top_k,
                sources=cfg.knowledge.sources,
                min_score=cfg.knowledge.min_score,
            )

        # 3. effective data class: a restricted chunk may never reach a cloud model
        effective_class = cfg.data_class
        for chunk in retrieved:
            if class_rank(chunk.data_class) > class_rank(effective_class):
                effective_class = chunk.data_class

        decision = self.router.route(
            effective_class, cfg.tier, principal.tenant, extra_fallback=cfg.fallback
        )
        if model_override:
            decision = self.router.pin(
                model_override, effective_class, reason=f"pinned: {model_override}"
            )
        candidates = list(decision.candidates)
        model_name = decision.model
        route_reason = decision.reason

        # 4. quota — checked before spending anything
        messages, citations = build_messages(
            cfg.system_prompt,
            message,
            retrieved,
            history=history,
            require_citations=cfg.guardrails.require_citations,
        )
        prompt_tokens = sum(estimate_tokens(m.content) for m in messages)
        if prompt_tokens > cfg.guardrails.max_input_tokens:
            raise ChatbotError(
                f"prompt is {prompt_tokens} tokens, assistant limit is "
                f"{cfg.guardrails.max_input_tokens}; reduce top_k or raise the limit"
            )
        if self.quota is not None:
            self.quota.check(principal, prompt_tokens + cfg.guardrails.max_output_tokens)
        prompt_hash = _hash_prompt(messages)

        # 5. model call with fallback across the eligible chain
        tools_schema = None
        if cfg.tools and self.tools is not None:
            tools_schema = self.tools.schemas(principal, cfg.tools) or None

        completion, model_name = self._call_with_fallback(
            candidates, messages, tools_schema, cfg
        )
        usage = usage.add(completion.usage)

        # 6. tool loop
        pending: dict | None = None
        iterations = 0
        while completion.tool_calls and iterations < self.max_tool_iterations:
            iterations += 1
            messages.append(
                Message(role="assistant", content=completion.text or "",
                        name="assistant")
            )
            stop_after_tools = False
            for call in completion.tool_calls:
                outcome = self._handle_tool(call, principal, cfg)
                if outcome.get("requires_approval"):
                    pending = outcome
                    stop_after_tools = True
                    break
                messages.append(
                    Message(role="tool", content=str(outcome.get("output")), name=call.name)
                )
            if stop_after_tools:
                break
            completion, model_name = self._call_with_fallback(
                candidates, messages, tools_schema, cfg
            )
            usage = usage.add(completion.usage)

        text = completion.text

        # 7. output guardrails
        out_pipeline = GuardrailPipeline()
        out_pipeline.add(PIIChecker(mode=cfg.guardrails.pii_mode))
        if cfg.guardrails.require_citations:
            out_pipeline.add(
                CitationChecker(
                    required=True,
                    min_coverage=cfg.guardrails.min_grounding,
                    block=cfg.guardrails.block_on_citation_failure,
                )
            )
        out = out_pipeline.run(text, citations=citations, chunks=retrieved)
        flags.extend(out.flags)
        if out.text:
            text = out.text
        if not out.allowed:
            raise GuardrailBlocked("output rejected by guardrails", out.flags)

        # 8. accounting
        if self.quota is not None and (usage.input_tokens or usage.output_tokens):
            self.quota.record(principal, usage)

        answer = Answer(
            text=text,
            assistant_id=cfg.id,
            model=model_name,
            trace_id=trace_id,
            citations=citations,
            usage=usage,
            guard_flags=sorted(set(flags)),
            pending_approval=pending,
            retrieved=len(retrieved),
            route_reason=route_reason,
        )
        # Egress accounting: how much of what class actually left the boundary.
        boundary = self.router.registry.get(model_name).boundary
        egress_tokens = usage.input_tokens if boundary == "external" else 0
        egress_class = effective_class if boundary == "external" else ""
        self._trace(
            trace_id, cfg, principal, message, model_name, retrieved,
            flags=answer.guard_flags, usage=usage, latency_ms=(time.perf_counter() - started) * 1000,
            citations=len(citations), pending=bool(pending), answer=text,
            prompt_hash=prompt_hash, boundary=boundary, egress_tokens=egress_tokens,
            egress_class=egress_class,
            citation_uris=[c.source_uri for c in citations],
        )
        return answer

    # ------------------------------------------------------------- internal
    def _call_with_fallback(self, candidates, messages, tools_schema, cfg):
        last_error: Exception | None = None
        for spec in candidates:
            client = self.endpoints.client_for(spec.provider, spec.name)
            try:
                completion = client.complete(
                    model=spec.name,
                    messages=messages,
                    tools=tools_schema,
                    max_tokens=cfg.guardrails.max_output_tokens,
                )
                return completion, spec.name
            except GatewayError as exc:
                last_error = exc
                if not exc.retryable:
                    raise
                continue
        raise GatewayRetry(f"all models failed; last error: {last_error}")

    def _handle_tool(self, call: ToolCall, principal: Principal, cfg: AssistantConfig) -> dict:
        if self.tools is None:
            raise ChatbotError("assistant declares tools but no registry is mounted")
        tool = self.tools.get(call.name)
        if tool.requires_approval:
            if self.approvals is None:
                raise ChatbotError("tool requires approval but no approval store is mounted")
            record = self.approvals.request(call.name, call.arguments, principal)
            return {
                "requires_approval": True,
                "approval_id": record.approval_id,
                "tool": call.name,
                "arguments": call.arguments,
                "summary": record.summary,
            }
        output = self.tools.execute(call.name, call.arguments, principal)
        return {"requires_approval": False, "output": output}

    def _trace(self, trace_id, cfg, principal, question, model, chunks, **kwargs) -> None:
        if self.tracer is None:
            return
        self.tracer.record(
            trace_id=trace_id,
            assistant_id=cfg.id,
            assistant_fingerprint=cfg.fingerprint(),
            principal=principal,
            question=question,
            model=model,
            chunks=chunks,
            **kwargs,
        )


def execute_approval(approvals: ApprovalStore, tools: ToolRegistry, approval_id: str,
                     actor: str) -> dict:
    """Approve and run a parked tool call with the requester's rights."""
    record = approvals.get(approval_id)
    output = tools.execute(record.tool, record.arguments, record.principal())
    decided = approvals.decide(approval_id, True, actor, result=str(output))
    return {"approval": decided.to_dict(), "output": output}


def _hash_prompt(messages: list[Message]) -> str:
    """Stable fingerprint of the assembled prompt (role + content, in order).

    Lets a replay answer "was the prompt even the same?" before it compares the
    answers — most regressions show up here first.
    """
    joined = "\n\x00".join(f"{m.role}:{m.content}" for m in messages)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]
