"""Tool layer: policy at the registry, human approval for side effects."""

from __future__ import annotations

import sqlite3

import pytest

from chatbot_platform.actions.registry import Tool, ToolRegistry
from chatbot_platform.errors import AuthorizationError
from chatbot_platform.gateway.providers.fake import FakeClient
from chatbot_platform.models import Completion, Principal, ToolCall
from chatbot_platform.orchestration.engine import execute_approval


def _tool(name: str = "danger", roles: tuple[str, ...] = ()) -> Tool:
    return Tool(
        name=name,
        description="test",
        parameters={"type": "object", "properties": {}},
        handler=lambda args, principal: {"ok": True},
        allowed_roles=roles,
    )


def test_role_gate_blocks_the_call() -> None:
    registry = ToolRegistry().add(_tool(roles=("admin",)))
    user = Principal(user_id="u", roles=("user",))
    assert registry.for_principal(user) == []
    with pytest.raises(AuthorizationError):
        registry.execute("danger", {}, user)


def test_schema_is_exposed_only_when_permitted() -> None:
    registry = ToolRegistry().add(_tool(roles=("admin",)))
    admin = Principal(user_id="a", roles=("admin",))
    assert len(registry.schemas(admin)) == 1
    assert registry.schemas(Principal(user_id="u", roles=("user",))) == []


def test_side_effect_is_parked_for_approval(platform, hr_user) -> None:
    platform.endpoints.register(
        "local",
        FakeClient(
            script=[
                Completion(
                    text="",
                    model="local-large",
                    tool_calls=[
                        ToolCall(
                            name="create_ticket",
                            arguments={"title": "VPN çalışmıyor", "body": "Bağlanamıyorum"},
                            call_id="c1",
                        )
                    ],
                )
            ]
        ),
    )
    answer = platform.engine.chat(
        "support", "/tool create_ticket {}", hr_user
    )
    assert answer.pending_approval is not None
    approval_id = answer.pending_approval["approval_id"]

    # nothing was written yet
    with pytest.raises(sqlite3.OperationalError):
        platform.store._conn.execute("SELECT * FROM tickets").fetchall()

    result = execute_approval(platform.approvals, platform.tools, approval_id, "admin")
    assert result["output"]["status"] == "created"
    rows = platform.store._conn.execute("SELECT title, created_by FROM tickets").fetchall()
    assert rows and rows[0][0] == "VPN çalışmıyor"
    assert rows[0][1] == hr_user.user_id


def test_read_only_tool_runs_without_approval(platform, hr_user) -> None:
    platform.endpoints.register(
        "local",
        FakeClient(
            script=[
                Completion(
                    text="",
                    model="local-large",
                    tool_calls=[ToolCall(name="lookup_employee", arguments={"employee_id": "E1042"})],
                ),
                Completion(text="Ayşe Yılmaz, İK biriminde [1].", model="local-large"),
            ]
        ),
    )
    answer = platform.engine.chat("support", "/tool lookup_employee {}", hr_user)
    assert answer.pending_approval is None
    assert "Ayşe" in answer.text


def test_approval_cannot_be_decided_twice(platform, hr_user) -> None:
    record = platform.approvals.request("create_ticket", {"title": "x", "body": "y"}, hr_user)
    platform.approvals.decide(record.approval_id, True, "admin")
    from chatbot_platform.errors import ToolError

    with pytest.raises(ToolError):
        platform.approvals.decide(record.approval_id, False, "admin")
