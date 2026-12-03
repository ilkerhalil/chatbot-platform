"""Example tools: one read-only lookup, one side effect behind approval."""

from __future__ import annotations

import json
import sqlite3

from ..models import Principal
from .registry import Tool, ToolRegistry

EMPLOYEE_SCHEMA = {
    "type": "object",
    "properties": {
        "employee_id": {"type": "string", "description": "Personel numarası, örn. E1042"},
    },
    "required": ["employee_id"],
    "additionalProperties": False,
}

TICKET_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Kısa başlık"},
        "body": {"type": "string", "description": "Ayrıntılı açıklama"},
        "priority": {"type": "string", "enum": ["low", "normal", "high"]},
    },
    "required": ["title", "body"],
    "additionalProperties": False,
}


def lookup_employee_tool(rows: dict[str, dict]) -> Tool:
    """Directory lookup. Read-only, no approval, scoped to a fixed dataset."""

    def handler(args: dict, principal: Principal) -> dict:
        emp = rows.get(str(args.get("employee_id", "")).upper())
        if not emp:
            return {"found": False}
        return {"found": True, **emp}

    return Tool(
        name="lookup_employee",
        description="Personel numarasından birim ve yönetici bilgisini getirir.",
        parameters=EMPLOYEE_SCHEMA,
        handler=handler,
        requires_approval=False,
        side_effect=False,
    )


def create_ticket_tool(db_path: str) -> Tool:
    """Side-effecting write. Always behind an approval."""

    def handler(args: dict, principal: Principal) -> dict:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS tickets ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, created_by TEXT,"
                " title TEXT, body TEXT, priority TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
            )
            cur = conn.execute(
                "INSERT INTO tickets (tenant, created_by, title, body, priority) VALUES (?,?,?,?,?)",
                (principal.tenant, principal.user_id, args.get("title", ""),
                 args.get("body", ""), args.get("priority", "normal")),
            )
            conn.commit()
            return {"ticket_id": cur.lastrowid, "status": "created"}
        finally:
            conn.close()

    return Tool(
        name="create_ticket",
        description="Destek talebi oluşturur. Onay gerektirir.",
        parameters=TICKET_SCHEMA,
        handler=handler,
        requires_approval=True,
        side_effect=True,
    )


def default_registry(db_path: str = "chatbot.db", employees: dict[str, dict] | None = None) -> ToolRegistry:
    if employees is None:
        employees = {
            "E1042": {"name": "Ayşe Yılmaz", "department": "İK", "manager": "M. Kaya"},
            "E2087": {"name": "Emre Demir", "department": "Finans", "manager": "S. Aydın"},
        }
    return ToolRegistry().add(lookup_employee_tool(employees)).add(create_ticket_tool(db_path))


def args_to_json(args: dict) -> str:
    return json.dumps(args, ensure_ascii=False)
