"""Abstention SLO — the two-sided quality metric for a grounded assistant.

Most teams track "answer rate" and optimise it upward, which is exactly how a RAG system becomes
confidently wrong. A grounded assistant has two failure modes and they pull in opposite directions:

* **unsupported answer** — it answered without a single citation. This is the hallucination that
  reaches a user, and the one an institution will hear about.
* **over-refusal** — it refused while the retrieved evidence was there. This is the assistant that
  gets abandoned, and it is invisible to an answer-rate metric.

One metric without the other is easy to game: refuse everything (0% unsupported, 100% useless) or
answer everything (0% over-refusal, hallucinations). The SLO holds both floors at once.

Computed from traces, not from the golden set — the golden set is a gate, this is an operation.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

REFUSAL_MARKERS: tuple[str, ...] = (
    "kaynaklarda yok",
    "bilmiyorum",
    "bulunamadı",
    "emin değilim",
    "cannot find",
    "don't know",
    "do not know",
    "not in the sources",
)


def is_refusal(answer: str) -> bool:
    lowered = (answer or "").lower()
    return any(marker in lowered for marker in REFUSAL_MARKERS)


@dataclass
class SloReport:
    total: int = 0
    answered: int = 0
    refused: int = 0
    unsupported: int = 0
    over_refusal: int = 0
    max_unsupported_rate: float = 0.02
    max_over_refusal_rate: float = 0.05
    min_requests: int = 10
    tenant: str | None = None

    # -- rates ----------------------------------------------------------
    @property
    def has_data(self) -> bool:
        return self.total >= self.min_requests

    @property
    def unsupported_rate(self) -> float:
        return round(self.unsupported / self.total, 4) if self.total else 0.0

    @property
    def over_refusal_rate(self) -> float:
        return round(self.over_refusal / self.total, 4) if self.total else 0.0

    @property
    def abstention_rate(self) -> float:
        return round(self.refused / self.total, 4) if self.total else 0.0

    @property
    def breaches(self) -> list[str]:
        out = []
        if self.unsupported_rate > self.max_unsupported_rate:
            out.append(
                f"unsupported {self.unsupported_rate:.1%} > limit {self.max_unsupported_rate:.1%}"
            )
        if self.over_refusal_rate > self.max_over_refusal_rate:
            out.append(
                f"over-refusal {self.over_refusal_rate:.1%} > limit {self.max_over_refusal_rate:.1%}"
            )
        return out

    @property
    def ok(self) -> bool:
        return not self.breaches

    def to_dict(self) -> dict:
        return {
            "total": self.total,
            "answered": self.answered,
            "refused": self.refused,
            "unsupported": self.unsupported,
            "over_refusal": self.over_refusal,
            "unsupported_rate": self.unsupported_rate,
            "over_refusal_rate": self.over_refusal_rate,
            "abstention_rate": self.abstention_rate,
            "max_unsupported_rate": self.max_unsupported_rate,
            "max_over_refusal_rate": self.max_over_refusal_rate,
            "min_requests": self.min_requests,
            "has_data": self.has_data,
            "breaches": self.breaches,
            "ok": self.ok,
        }

    def render(self) -> str:
        lines = [
            f"abstention SLO{' — tenant=' + self.tenant if self.tenant else ''}",
            f"  requests analysed   {self.total} "
            f"(answered {self.answered}, refused {self.refused})",
            f"  unsupported answers {self.unsupported} ({self.unsupported_rate:.1%})"
            f"   limit {self.max_unsupported_rate:.1%}",
            f"  over-refusal        {self.over_refusal} ({self.over_refusal_rate:.1%})"
            f"   limit {self.max_over_refusal_rate:.1%}",
            f"  abstention rate     {self.abstention_rate:.1%}",
        ]
        if not self.has_data:
            lines.append(
                f"  verdict: NOT ENOUGH DATA ({self.total} < {self.min_requests} requests) — "
                "no judgement"
            )
        else:
            lines.append("  verdict: " + ("OK" if self.ok else "BREACH"))
            for breach in self.breaches:
                lines.append(f"    - {breach}")
        return "\n".join(lines)


class AbstentionSlo:
    def __init__(
        self,
        db_path: str | Path,
        max_unsupported_rate: float = 0.02,
        max_over_refusal_rate: float = 0.05,
        min_requests: int = 10,
    ) -> None:
        self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row
        self.max_unsupported_rate = max_unsupported_rate
        self.max_over_refusal_rate = max_over_refusal_rate
        self.min_requests = min_requests

    def report(self, tenant: str | None = None, month: str | None = None) -> SloReport:
        sql = [
            "SELECT answer_text, citations, retrieved FROM traces",
            # Blocked requests have no answer; counting them as "unsupported" would
            # punish the guardrail for doing its job.
            "WHERE error = '' AND answer_text != ''",
        ]
        params: list[object] = []
        if tenant:
            sql.append("AND tenant = ?")
            params.append(tenant)
        if month:
            sql.append("AND substr(ts,1,7) = ?")
            params.append(month)

        rows = self._conn.execute("\n".join(sql), params).fetchall()
        report = SloReport(
            max_unsupported_rate=self.max_unsupported_rate,
            max_over_refusal_rate=self.max_over_refusal_rate,
            min_requests=self.min_requests,
            tenant=tenant,
        )
        for row in rows:
            report.total += 1
            refused = is_refusal(row["answer_text"])
            if refused:
                report.refused += 1
                if int(row["retrieved"] or 0) > 0:
                    report.over_refusal += 1
            else:
                report.answered += 1
                if int(row["citations"] or 0) == 0:
                    report.unsupported += 1
        return report

    def close(self) -> None:
        self._conn.close()
