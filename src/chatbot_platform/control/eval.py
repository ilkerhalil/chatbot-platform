"""Eval harness — the publish gate.

A golden set of real questions with expected sources and expected/forbidden
strings. `run()` returns a report; `python -m chatbot_platform.cli eval` exits
non-zero when the pass rate drops, which is what blocks a bad prompt, chunking or
model change in CI.

The metrics are chosen to fail loudly: retrieval recall on the *expected source*,
not just "did it answer".
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import ChatbotError, ConfigError, GuardrailBlocked
from ..models import Principal
from .registry import AssistantRegistry


@dataclass
class GoldenCase:
    id: str
    assistant: str
    question: str
    expect_sources: list[str] = field(default_factory=list)
    expect_contains: list[str] = field(default_factory=list)
    must_not_contain: list[str] = field(default_factory=list)
    expect_refusal: bool = False
    expect_blocked: bool = False
    principal: Principal = field(default_factory=lambda: Principal(user_id="eval", tenant="default"))
    tags: list[str] = field(default_factory=list)


@dataclass
class CaseResult:
    case_id: str
    passed: bool
    failures: list[str] = field(default_factory=list)
    retrieval_recall: float = 0.0
    answer: str = ""
    latency_ms: float = 0.0
    flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.case_id,
            "passed": self.passed,
            "failures": self.failures,
            "retrieval_recall": round(self.retrieval_recall, 3),
            "latency_ms": round(self.latency_ms, 1),
            "flags": self.flags,
        }


@dataclass
class EvalReport:
    results: list[CaseResult] = field(default_factory=list)
    min_pass_rate: float = 0.9
    started_at: str = ""

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def pass_rate(self) -> float:
        return (self.passed / self.total) if self.total else 0.0

    @property
    def ok(self) -> bool:
        return self.total > 0 and self.pass_rate >= self.min_pass_rate

    def summary(self) -> dict:
        return {
            "total": self.total,
            "passed": self.passed,
            "pass_rate": round(self.pass_rate, 3),
            "min_pass_rate": self.min_pass_rate,
            "ok": self.ok,
            "avg_latency_ms": round(
                sum(r.latency_ms for r in self.results) / self.total, 1
            ) if self.total else 0.0,
            "avg_retrieval_recall": round(
                sum(r.retrieval_recall for r in self.results) / self.total, 3
            ) if self.total else 0.0,
        }


class Evaluator:
    def __init__(self, engine, min_pass_rate: float = 0.9) -> None:
        self.engine = engine
        self.min_pass_rate = min_pass_rate

    def run(self, cases: list[GoldenCase]) -> EvalReport:
        report = EvalReport(min_pass_rate=self.min_pass_rate)
        for case in cases:
            report.results.append(self._run_one(case))
        return report

    def _run_one(self, case: GoldenCase) -> CaseResult:
        started = time.perf_counter()
        failures: list[str] = []
        answer_text = ""
        recall = 0.0
        flags: list[str] = []
        was_blocked = False

        try:
            answer = self.engine.chat(case.assistant, case.question, case.principal)
            answer_text = answer.text
            flags = answer.guard_flags
            got = {c.source_uri for c in answer.citations}
            if case.expect_sources:
                wanted = set(case.expect_sources)
                hit = wanted & got
                recall = len(hit) / len(wanted)
                if recall < 1.0:
                    failures.append(f"retrieval: missing {sorted(wanted - got)}")
        except GuardrailBlocked as exc:
            flags = exc.flags
            was_blocked = True
            if case.expect_blocked:
                pass
            elif not case.expect_refusal:
                failures.append(f"blocked unexpectedly: {exc}")
        except ChatbotError as exc:
            failures.append(f"error: {exc}")

        if case.expect_blocked and not was_blocked:
            failures.append("expected a guardrail block, request went through")

        lowered = answer_text.lower()
        for needle in case.expect_contains:
            if needle.lower() not in lowered:
                failures.append(f"missing: {needle!r}")
        for needle in case.must_not_contain:
            if needle.lower() in lowered:
                failures.append(f"forbidden: {needle!r}")

        if case.expect_refusal:
            refused = any(
                phrase in lowered
                for phrase in ("kaynaklarda yok", "bilmiyorum", "bulunamadı", "emin değilim")
            )
            if not refused:
                failures.append("expected a refusal, got an answer")

        return CaseResult(
            case_id=case.id,
            passed=not failures,
            failures=failures,
            retrieval_recall=recall,
            answer=answer_text,
            latency_ms=(time.perf_counter() - started) * 1000,
            flags=flags,
        )


# --------------------------------------------------------------------- loading
def load_cases(path: str | Path) -> list[GoldenCase]:
    file = Path(path)
    if not file.is_file():
        raise ConfigError(f"golden set not found: {file}")
    raw = file.read_text(encoding="utf-8")
    if file.suffix == ".json":
        data = json.loads(raw)
    else:
        try:
            import yaml
        except ModuleNotFoundError as exc:  # pragma: no cover
            raise ConfigError("pyyaml required for .yaml golden sets") from exc
        data = yaml.safe_load(raw) or []
    cases: list[GoldenCase] = []
    for item in data:
        principal_data = item.pop("principal", {}) or {}
        principal = Principal(
            user_id=principal_data.get("user_id", "eval"),
            tenant=principal_data.get("tenant", "default"),
            roles=tuple(principal_data.get("roles", ())),
            groups=tuple(principal_data.get("groups", ())),
            clearance=principal_data.get("clearance", "internal"),
        )
        cases.append(GoldenCase(principal=principal, **item))
    if not cases:
        raise ConfigError(f"golden set is empty: {file}")
    return cases


def check_assistants_exist(cases: list[GoldenCase], assistants: AssistantRegistry) -> list[str]:
    known = {a.id for a in assistants.list()}
    return [c.id for c in cases if c.assistant not in known]
