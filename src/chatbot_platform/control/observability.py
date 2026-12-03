"""Observability: one record per request, queryable.

Every answer is worth exactly as much as the record that explains it: which
model, which chunks, which flags, how many tokens, how long. `stats()` is what a
p95 dashboard would read; `recent()` is what an on-call engineer reads.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path

from ..models import Principal, Usage

_SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    trace_id             TEXT PRIMARY KEY,
    ts                   TEXT NOT NULL,
    tenant               TEXT NOT NULL,
    user_id              TEXT NOT NULL,
    assistant_id         TEXT NOT NULL,
    assistant_fingerprint TEXT NOT NULL DEFAULT '',
    model                TEXT NOT NULL DEFAULT '',
    question             TEXT NOT NULL DEFAULT '',
    answer_chars         INTEGER NOT NULL DEFAULT 0,
    retrieved            INTEGER NOT NULL DEFAULT 0,
    citations            INTEGER NOT NULL DEFAULT 0,
    input_tokens         INTEGER NOT NULL DEFAULT 0,
    output_tokens        INTEGER NOT NULL DEFAULT 0,
    cost_usd             REAL NOT NULL DEFAULT 0,
    latency_ms           REAL NOT NULL DEFAULT 0,
    flags                TEXT NOT NULL DEFAULT '[]',
    pending_approval     INTEGER NOT NULL DEFAULT 0,
    error                TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_traces_ts ON traces(ts);
"""


class Tracer:
    def __init__(self, db_path: str | Path = "chatbot.db", store_questions: bool = True) -> None:
        self.store_questions = store_questions
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def record(
        self,
        *,
        trace_id: str,
        assistant_id: str,
        assistant_fingerprint: str = "",
        principal: Principal,
        question: str,
        model: str,
        chunks: list | None = None,
        flags: list[str] | None = None,
        usage: Usage | None = None,
        latency_ms: float = 0.0,
        citations: int = 0,
        pending: bool = False,
        error: str = "",
        answer: str = "",
    ) -> None:
        usage = usage or Usage()
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO traces
                   (trace_id, ts, tenant, user_id, assistant_id, assistant_fingerprint, model,
                    question, answer_chars, retrieved, citations, input_tokens, output_tokens,
                    cost_usd, latency_ms, flags, pending_approval, error)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    trace_id,
                    dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
                    principal.tenant,
                    principal.user_id,
                    assistant_id,
                    assistant_fingerprint,
                    model,
                    question if self.store_questions else "[redacted]",
                    len(answer),
                    len(chunks or []),
                    citations,
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.cost_usd,
                    round(latency_ms, 2),
                    json.dumps(sorted(set(flags or [])), ensure_ascii=False),
                    1 if pending else 0,
                    error,
                ),
            )
            self._conn.commit()

    def recent(self, limit: int = 20) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM traces ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def stats(self, tenant: str | None = None) -> dict:
        where, params = ("WHERE tenant=?", [tenant]) if tenant else ("", [])
        row = self._conn.execute(
            f"""SELECT COUNT(*) AS requests,
                       COALESCE(SUM(input_tokens+output_tokens),0) AS tokens,
                       COALESCE(SUM(cost_usd),0) AS cost_usd,
                       COALESCE(AVG(latency_ms),0) AS avg_latency_ms,
                       COALESCE(SUM(pending_approval),0) AS approvals,
                       COALESCE(SUM(CASE WHEN error != '' THEN 1 ELSE 0 END),0) AS errors
                FROM traces {where}""",
            params,
        ).fetchone()
        stats = dict(row)
        lat = self._conn.execute(
            f"SELECT latency_ms FROM traces {where} ORDER BY latency_ms", params
        ).fetchall()
        values = [r[0] for r in lat]
        stats["p95_latency_ms"] = _percentile(values, 0.95)
        stats["cost_usd"] = round(float(stats["cost_usd"]), 6)
        stats["avg_latency_ms"] = round(float(stats["avg_latency_ms"]), 2)
        return stats

    def flags(self, limit: int = 500) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self.recent(limit):
            for flag in json.loads(row["flags"]):
                counts[flag] = counts.get(flag, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: -kv[1]))

    def close(self) -> None:
        self._conn.close()


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    idx = min(len(values) - 1, int(round(q * (len(values) - 1))))
    return round(values[idx], 2)
