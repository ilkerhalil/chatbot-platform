"""Egress ledger — what left the building, in which data class, for whom.

Token dashboards answer "what did we spend". This answers the question an
institution actually gets asked in an audit: *how much restricted content was
processed outside our boundary, by which assistant, in which month.*

`restricted_egress` must always be 0. It is 0 not because the ledger is careful
but because the router refuses to send restricted data to an external model; the
ledger is the proof, and a non-zero value is an incident.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LedgerRow:
    month: str
    tenant: str
    assistant_id: str
    model: str
    boundary: str
    data_class: str
    requests: int
    egress_tokens: int
    cost_usd: float

    def to_dict(self) -> dict:
        return {
            "month": self.month,
            "tenant": self.tenant,
            "assistant_id": self.assistant_id,
            "model": self.model,
            "boundary": self.boundary,
            "data_class": self.data_class or "-",
            "requests": self.requests,
            "egress_tokens": self.egress_tokens,
            "cost_usd": round(self.cost_usd, 6),
        }


class EgressLedger:
    def __init__(self, db_path: str | Path) -> None:
        self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row

    def rows(self, tenant: str | None = None, month: str | None = None) -> list[LedgerRow]:
        sql = [
            "SELECT substr(ts,1,7) AS month, tenant, assistant_id, model, boundary,",
            "       egress_class AS data_class, COUNT(*) AS requests,",
            "       COALESCE(SUM(egress_tokens),0) AS egress_tokens,",
            "       COALESCE(SUM(cost_usd),0) AS cost_usd",
            "FROM traces",
            "WHERE 1=1",
        ]
        params: list[object] = []
        if tenant:
            sql.append("  AND tenant = ?")
            params.append(tenant)
        if month:
            sql.append("  AND substr(ts,1,7) = ?")
            params.append(month)
        sql.append("GROUP BY month, tenant, assistant_id, model, boundary, egress_class")
        sql.append("ORDER BY month DESC, egress_tokens DESC")
        rows = self._conn.execute("\n".join(sql), params).fetchall()
        return [
            LedgerRow(
                month=r["month"],
                tenant=r["tenant"],
                assistant_id=r["assistant_id"],
                model=r["model"],
                boundary=r["boundary"],
                data_class=r["data_class"],
                requests=int(r["requests"]),
                egress_tokens=int(r["egress_tokens"]),
                cost_usd=float(r["cost_usd"]),
            )
            for r in rows
        ]

    def summary(self, tenant: str | None = None, month: str | None = None) -> dict:
        rows = self.rows(tenant, month)
        external = [r for r in rows if r.boundary == "external"]
        by_class: dict[str, int] = {}
        for row in external:
            key = row.data_class or "unknown"
            by_class[key] = by_class.get(key, 0) + row.egress_tokens
        return {
            "requests": sum(r.requests for r in rows),
            "external_requests": sum(r.requests for r in external),
            "external_egress_tokens": sum(r.egress_tokens for r in external),
            "on_prem_requests": sum(r.requests for r in rows if r.boundary == "on_prem"),
            "external_by_data_class": dict(sorted(by_class.items())),
            "restricted_egress": by_class.get("restricted", 0),
            "cost_usd": round(sum(r.cost_usd for r in rows), 6),
        }

    def close(self) -> None:
        self._conn.close()


def render(rows: list[LedgerRow], summary: dict | None = None) -> str:
    if not rows:
        return "no requests recorded"
    header = (
        f"{'month':8} {'tenant':10} {'assistant':12} {'model':14} "
        f"{'boundary':9} {'class':11} {'req':>5} {'egress_tok':>11}"
    )
    lines = [header, "-" * len(header)]
    for row in rows:
        lines.append(
            f"{row.month:8} {row.tenant:10} {row.assistant_id:12} {row.model:14} "
            f"{row.boundary or '-':9} {row.data_class or '-':11} {row.requests:5d} "
            f"{row.egress_tokens:11d}"
        )
    if summary:
        lines.append("")
        lines.append(
            f"external egress: {summary['external_egress_tokens']} tokens "
            f"over {summary['external_requests']} request(s) — "
            f"by class: {summary['external_by_data_class'] or '{}'}"
        )
        verdict = "OK" if summary["restricted_egress"] == 0 else "VIOLATION"
        lines.append(f"restricted egress: {summary['restricted_egress']} tokens → {verdict}")
    return "\n".join(lines)
