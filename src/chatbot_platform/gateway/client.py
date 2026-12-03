"""OpenAI-compatible client written on the standard library.

One client talks to any endpoint that speaks `/v1/chat/completions`: a hosted
provider, a local vLLM/TGI server, or Ollama's compatibility layer. Swapping the
backend is a base_url change — that is the whole point of the gateway layer.

Streaming is intentionally not implemented here: the channel adapter streams
from the orchestrator, not from the model client, so the retry/fallback logic
stays in one place.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Protocol

from ..errors import ChatbotError
from ..models import Completion, Message, ToolCall, Usage
from .pricing import cost_usd


class LLMClient(Protocol):
    def complete(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> Completion: ...


class GatewayError(ChatbotError):
    """Upstream model call failed (retryable in most cases)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.status is None or self.status in (408, 409, 425, 429) or self.status >= 500


class OpenAICompatibleClient:
    """Minimal, dependency-free OpenAI-compatible client."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        timeout: float = 60.0,
        price_table: dict[str, tuple[float, float]] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.price_table = price_table

    # -- internal -------------------------------------------------------
    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:500]
            raise GatewayError(f"upstream {exc.code}: {body}", status=exc.code) from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise GatewayError(f"upstream unreachable: {exc}") from exc

    # -- public ---------------------------------------------------------
    def complete(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> Completion:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [m.to_dict() for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        started = time.perf_counter()
        body = self._post("/chat/completions", payload)
        latency_ms = (time.perf_counter() - started) * 1000

        choices = body.get("choices") or []
        if not choices:
            raise GatewayError("upstream returned no choices")
        choice = choices[0]
        message = choice.get("message") or {}
        text = message.get("content") or ""

        tool_calls: list[ToolCall] = []
        for raw in message.get("tool_calls") or []:
            fn = raw.get("function") or {}
            args = fn.get("arguments") or "{}"
            try:
                parsed = json.loads(args) if isinstance(args, str) else dict(args)
            except json.JSONDecodeError:
                parsed = {"_raw": args}
            tool_calls.append(
                ToolCall(name=fn.get("name", ""), arguments=parsed, call_id=raw.get("id", ""))
            )

        raw_usage = body.get("usage") or {}
        input_tokens = int(raw_usage.get("prompt_tokens") or 0)
        output_tokens = int(raw_usage.get("completion_tokens") or 0)

        return Completion(
            text=text,
            model=body.get("model", model),
            usage=Usage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost_usd(model, input_tokens, output_tokens, self.price_table),
            ),
            tool_calls=tool_calls,
            finish_reason=choice.get("finish_reason") or "stop",
            latency_ms=round(latency_ms, 2),
        )


class EndpointPool:
    """Resolves a provider key to a configured client, so routing stays declarative.

    providers:
      local:
        base_url: http://127.0.0.1:8000/v1
        api_key_env: LOCAL_LLM_KEY   # optional
      openai:
        base_url: https://api.openai.com/v1
        api_key_env: OPENAI_API_KEY
    """

    def __init__(self, providers: dict[str, dict[str, Any]], clients: dict[str, LLMClient] | None = None):
        self.providers = providers
        self._clients: dict[str, LLMClient] = dict(clients or {})

    def register(self, key: str, client: LLMClient) -> None:
        self._clients[key] = client

    def client_for(self, provider: str, model: str) -> LLMClient:
        if provider in self._clients:
            return self._clients[provider]
        cfg = self.providers.get(provider)
        if not cfg:
            raise GatewayError(f"no provider configured for {provider!r}")
        import os

        api_key = ""
        if cfg.get("api_key_env"):
            api_key = os.environ.get(cfg["api_key_env"], "")
        client = OpenAICompatibleClient(
            base_url=cfg["base_url"],
            api_key=api_key,
            timeout=float(cfg.get("timeout", 60)),
        )
        self._clients[provider] = client
        return client
