"""Human-in-the-loop approvals for side-effecting tools.

A model that can create a ticket can also create a thousand. Anything with a
side effect on a system of record is parked here first; approval executes it with
the *original* principal's rights, so an approver cannot escalate what the
requester could not have done.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

from ..errors import ToolError
from ..models import Principal

_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    tenant      TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    groups      TEXT NOT NULL DEFAULT '[]',
    tool        TEXT NOT NULL,
    arguments   TEXT NOT NULL DEFAULT '{}',
    summary     TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  TEXT NOT NULL,
    decided_at  TEXT NOT NULL DEFAULT '',
    decided_by  TEXT NOT NULL DEFAULT '',
    result      TEXT NOT NULL DEFAULT ''
);
"""


@dataclass
class Approval:
    approval_id: str
    tenant: str
    user_id: str
    groups: tuple[str, ...]
    tool: str
    arguments: dict
    summary: str
    status: str
    created_at: str
    decided_at: str = ""
    decided_by: str = ""
    result: str = ""

    def principal(self) -> Principal:
        return Principal(user_id=self.user_id, tenant=self.tenant, groups=self.groups)

    def to_dict(self) -> dict:
        return {
            "approval_id": self.approval_id,
            "tool": self.tool,
            "arguments": self.arguments,
            "summary": self.summary,
            "status": self.status,
            "created_at": self.created_at,
            "user_id": self.user_id,
        }


class ApprovalStore:
    def __init__(self, db_path: str | Path = "chatbot.db") -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def request(self, tool: str, arguments: dict, principal: Principal, summary: str = "") -> Approval:
        record = Approval(
            approval_id=f"ap_{uuid.uuid4().hex[:12]}",
            tenant=principal.tenant,
            user_id=principal.user_id,
            groups=principal.groups,
            tool=tool,
            arguments=arguments,
            summary=summary or f"{tool}({', '.join(f'{k}={v}' for k, v in arguments.items())})",
            status="pending",
            created_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        )
        with self._lock:
            self._conn.execute(
                "INSERT INTO approvals (approval_id, tenant, user_id, groups, tool, arguments,"
                " summary, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (record.approval_id, record.tenant, record.user_id, json.dumps(list(record.groups)),
                 record.tool, json.dumps(record.arguments, ensure_ascii=False),
                 record.summary, record.status, record.created_at),
            )
            self._conn.commit()
        return record

    def get(self, approval_id: str) -> Approval:
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE approval_id=?", (approval_id,)
        ).fetchone()
        if row is None:
            raise ToolError(f"unknown approval {approval_id!r}")
        return self._row(row)

    def pending(self, tenant: str | None = None) -> list[Approval]:
        sql = "SELECT * FROM approvals WHERE status='pending'"
        params: list[object] = []
        if tenant:
            sql += " AND tenant=?"
            params.append(tenant)
        rows = self._conn.execute(sql + " ORDER BY created_at", params).fetchall()
        return [self._row(r) for r in rows]

    def decide(self, approval_id: str, approved: bool, actor: str, result: str = "") -> Approval:
        decision = "approved" if approved else "rejected"
        with self._lock:
            cur = self._conn.execute(
                "UPDATE approvals SET status=?, decided_at=?, decided_by=?, result=?"
                " WHERE approval_id=? AND status='pending'",
                (decision, dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                 actor, result, approval_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise ToolError(f"approval {approval_id!r} is not pending")
        return self.get(approval_id)

    @staticmethod
    def _row(row: sqlite3.Row) -> Approval:
        return Approval(
            approval_id=row["approval_id"],
            tenant=row["tenant"],
            user_id=row["user_id"],
            groups=tuple(json.loads(row["groups"])),
            tool=row["tool"],
            arguments=json.loads(row["arguments"]),
            summary=row["summary"],
            status=row["status"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
            decided_by=row["decided_by"],
            result=row["result"],
        )
