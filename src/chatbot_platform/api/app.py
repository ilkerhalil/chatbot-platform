"""HTTP channel: a thin FastAPI surface over the engine.

Every request is authenticated before it reaches orchestration, and every error
class maps to a distinct status code — a 429 for quota is not a 403 for
authorization, and neither is a 500.

NOTE: no `from __future__ import annotations` here. FastAPI resolves string
annotations against *module* globals, so a locally-defined request model would be
silently treated as a query parameter (HTTP 422 "field required").
"""

from typing import Any

from .. import __version__
from ..channels.base import CliChannel
from ..errors import (
    AuthError,
    AuthorizationError,
    ChatbotError,
    ConfigError,
    GuardrailBlocked,
    NoEligibleModel,
    QuotaExceeded,
    ToolError,
)
from ..models import Principal
from ..orchestration.engine import execute_approval
from ..runtime import Platform


def create_app(platform: Platform):
    from fastapi import Depends, FastAPI, Header, HTTPException
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel, Field

    app = FastAPI(
        title="chatbot-platform",
        version=__version__,
        description="Centralized chatbot platform: gateway, RAG with in-query ACL, guardrails, approvals.",
    )
    app.state.platform = platform
    channel = CliChannel(platform.engine)

    # -- schemas --------------------------------------------------------
    class ChatRequest(BaseModel):
        assistant: str = Field(..., description="assistant id from assistants/*.yaml")
        message: str
        session_id: str | None = None
        history: list[dict[str, str]] | None = Field(
            default=None, description="prior turns: [{role, content}]"
        )

    class ApprovalRequest(BaseModel):
        actor: str = "approver"

    # -- dependencies ---------------------------------------------------
    def get_platform() -> Platform:
        return app.state.platform

    def get_principal(authorization: str | None = Header(default=None)) -> Principal:
        try:
            return platform.authenticator.authenticate(authorization)
        except AuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    # -- error mapping --------------------------------------------------
    @app.exception_handler(GuardrailBlocked)
    async def _guard(_request, exc: GuardrailBlocked):
        return JSONResponse(status_code=400, content={"error": "guardrail_blocked",
                                                      "detail": str(exc), "flags": exc.flags})

    @app.exception_handler(QuotaExceeded)
    async def _quota(_request, exc: QuotaExceeded):
        return JSONResponse(status_code=429, content={"error": "quota_exceeded",
                                                      "detail": str(exc)})

    @app.exception_handler(AuthorizationError)
    async def _authz(_request, exc: AuthorizationError):
        return JSONResponse(status_code=403, content={"error": "forbidden",
                                                      "detail": str(exc)})

    @app.exception_handler(ConfigError)
    async def _config(_request, exc: ConfigError):
        return JSONResponse(status_code=404, content={"error": "not_found",
                                                      "detail": str(exc)})

    @app.exception_handler(NoEligibleModel)
    async def _no_model(_request, exc: NoEligibleModel):
        return JSONResponse(status_code=503, content={"error": "no_eligible_model",
                                                      "detail": str(exc)})

    @app.exception_handler(ToolError)
    async def _tool(_request, exc: ToolError):
        return JSONResponse(status_code=422, content={"error": "tool_error",
                                                      "detail": str(exc)})

    @app.exception_handler(ChatbotError)
    async def _generic(_request, exc: ChatbotError):
        return JSONResponse(status_code=500, content={"error": "internal",
                                                      "detail": str(exc)})

    # -- routes ---------------------------------------------------------
    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "version": __version__, "knowledge": platform.store.count()}

    @app.get("/v1/assistants")
    def list_assistants(principal: Principal = Depends(get_principal)) -> list[dict]:
        return [a.to_dict() for a in platform.assistants.list() if a.enabled]

    @app.get("/v1/assistants/{assistant_id}")
    def get_assistant(assistant_id: str, principal: Principal = Depends(get_principal)) -> dict:
        return platform.assistants.get(assistant_id).to_dict()

    @app.post("/v1/chat")
    def chat(body: ChatRequest, principal: Principal = Depends(get_principal)) -> dict:
        from ..models import Message

        history = [Message(role=m["role"], content=m["content"]) for m in (body.history or [])]
        inbound = channel.receive(
            {"assistant": body.assistant, "text": body.message, "session_id": body.session_id or ""}
        )
        inbound.history = history
        out = channel.handle(inbound, principal)
        payload = out.answer.to_dict()
        payload["text_with_citations"] = out.with_citations()
        return payload

    @app.get("/v1/approvals")
    def list_approvals(principal: Principal = Depends(get_principal)) -> list[dict]:
        return [a.to_dict() for a in platform.approvals.pending(principal.tenant)]

    @app.post("/v1/approvals/{approval_id}/approve")
    def approve(
        approval_id: str,
        body: ApprovalRequest,
        principal: Principal = Depends(get_principal),
    ) -> dict:
        if not principal.has_role("admin", "approver"):
            raise AuthorizationError("approval requires role admin|approver")
        return execute_approval(platform.approvals, platform.tools, approval_id, body.actor)

    @app.get("/v1/stats")
    def stats(principal: Principal = Depends(get_principal)) -> dict:
        return {
            "quota": platform.quota.snapshot(principal),
            "traces": platform.tracer.stats(principal.tenant),
            "flags": platform.tracer.flags(),
            "knowledge": platform.store.count(),
        }

    return app


def app_from_config(config_path: str = "platform.yaml", offline: bool = False):
    """Uvicorn target: `uvicorn chatbot_platform.api.app:app_from_config`."""
    platform = Platform.load(config_path, offline=offline)
    return create_app(platform)
