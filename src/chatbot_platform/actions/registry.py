"""Tool registry.

A tool is a name, a JSON schema, a handler and two policy flags. The model only
ever sees the schema; whether the call is allowed, and whether it needs a human,
is decided here — not by the prompt.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..errors import AuthorizationError, ConfigError, ToolError
from ..models import Principal

Handler = Callable[[dict[str, Any], Principal], Any]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Handler
    requires_approval: bool = False
    allowed_roles: tuple[str, ...] = ()
    side_effect: bool = False
    timeout_s: float = 10.0

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def permitted(self, principal: Principal) -> bool:
        return not self.allowed_roles or principal.has_role(*self.allowed_roles)


@dataclass
class ToolRegistry:
    tools: dict[str, Tool] = field(default_factory=dict)

    def add(self, tool: Tool) -> ToolRegistry:
        if tool.name in self.tools:
            raise ConfigError(f"duplicate tool {tool.name!r}")
        self.tools[tool.name] = tool
        return self

    def get(self, name: str) -> Tool:
        try:
            return self.tools[name]
        except KeyError as exc:
            raise ToolError(f"unknown tool {name!r}") from exc

    def for_principal(self, principal: Principal, names: list[str] | None = None) -> list[Tool]:
        selected = [self.tools[n] for n in (names or []) if n in self.tools]
        if names is None:
            selected = list(self.tools.values())
        return [t for t in selected if t.permitted(principal)]

    def schemas(self, principal: Principal, names: list[str] | None = None) -> list[dict[str, Any]]:
        return [t.schema() for t in self.for_principal(principal, names)]

    def execute(self, name: str, arguments: dict[str, Any], principal: Principal) -> Any:
        tool = self.get(name)
        if not tool.permitted(principal):
            raise AuthorizationError(
                f"{principal.user_id} may not call tool {name!r} "
                f"(requires {', '.join(tool.allowed_roles)})"
            )
        try:
            return tool.handler(arguments, principal)
        except (ToolError, AuthorizationError):
            raise
        except Exception as exc:  # noqa: BLE001 - tool failures are data, not crashes
            raise ToolError(f"{name} failed: {exc}") from exc
