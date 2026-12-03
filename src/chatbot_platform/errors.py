"""Exception hierarchy. Every layer raises one of these, never bare Exception."""

from __future__ import annotations


class ChatbotError(Exception):
    """Base class for all platform errors."""


class ConfigError(ChatbotError):
    """Assistant/model configuration is invalid or missing."""


class AuthError(ChatbotError):
    """Principal could not be authenticated."""


class AuthorizationError(ChatbotError):
    """Principal is authenticated but not permitted."""


class QuotaExceeded(ChatbotError):
    """Token budget for the tenant/user/period is exhausted."""


class GuardrailBlocked(ChatbotError):
    """Input or output failed a guardrail check."""

    def __init__(self, message: str, flags: list[str] | None = None) -> None:
        super().__init__(message)
        self.flags = flags or []


class NoEligibleModel(ChatbotError):
    """No model in the registry is allowed for this data class / tier."""


class ToolError(ChatbotError):
    """Tool invocation failed."""


class RetrievalError(ChatbotError):
    """Knowledge layer could not answer the query."""


class GatewayRetry(ChatbotError):
    """Every model in the fallback chain failed."""
