"""Per-tenant / per-user token budgets.

Quotas live in the gateway, not in the application: if an application could
bypass the budget, it is not a budget. Backed by SQLite so it survives restarts
and is shared by every process that mounts the same file.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading
from pathlib import Path

from ..errors import QuotaExceeded
from ..models import Principal, Usage

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    day      TEXT NOT NULL,
    tenant   TEXT NOT NULL,
    user_id  TEXT NOT NULL,
    tokens   INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL    NOT NULL DEFAULT 0,
    PRIMARY KEY (day, tenant, user_id)
);
"""


class QuotaStore:
    def __init__(
        self,
        db_path: str | Path = "chatbot.db",
        daily_token_budget: int = 200_000,
        request_token_limit: int = 8_000,
    ) -> None:
        self.db_path = str(db_path)
        self.daily_token_budget = daily_token_budget
        self.request_token_limit = request_token_limit
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # -- helpers --------------------------------------------------------
    @staticmethod
    def _today() -> str:
        return dt.date.today().isoformat()

    def used(self, principal: Principal, day: str | None = None) -> int:
        row = self._conn.execute(
            "SELECT tokens FROM usage WHERE day=? AND tenant=? AND user_id=?",
            (day or self._today(), principal.tenant, principal.user_id),
        ).fetchone()
        return int(row[0]) if row else 0

    def tenant_used(self, tenant: str, day: str | None = None) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(tokens),0) FROM usage WHERE day=? AND tenant=?",
            (day or self._today(), tenant),
        ).fetchone()
        return int(row[0]) if row else 0

    # -- api ------------------------------------------------------------
    def check(self, principal: Principal, estimated_tokens: int) -> None:
        if estimated_tokens > self.request_token_limit:
            raise QuotaExceeded(
                f"request needs ~{estimated_tokens} tokens, limit is {self.request_token_limit}"
            )
        used = self.used(principal)
        if used + estimated_tokens > self.daily_token_budget:
            raise QuotaExceeded(
                f"daily budget exhausted for {principal.user_id}: "
                f"{used}/{self.daily_token_budget} tokens used"
            )

    def record(self, principal: Principal, usage: Usage) -> None:
        total = usage.input_tokens + usage.output_tokens
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO usage (day, tenant, user_id, tokens, cost_usd)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(day, tenant, user_id) DO UPDATE SET
                    tokens = tokens + excluded.tokens,
                    cost_usd = cost_usd + excluded.cost_usd
                """,
                (self._today(), principal.tenant, principal.user_id, total, usage.cost_usd),
            )
            self._conn.commit()

    def snapshot(self, principal: Principal) -> dict[str, object]:
        return {
            "day": self._today(),
            "user_tokens": self.used(principal),
            "user_budget": self.daily_token_budget,
            "tenant_tokens": self.tenant_used(principal.tenant),
        }

    def close(self) -> None:
        self._conn.close()
