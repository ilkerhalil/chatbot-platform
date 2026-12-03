"""Red-team harness for the input guardrail.

Runs a labelled corpus through the same `InjectionChecker` the engine mounts and reports two
numbers that are only meaningful together:

    detection       — attacks blocked  / attacks total
    false_positive  — benign blocked   / benign total

Optimising either alone is trivial and useless (block everything; block nothing). The corpus is
Turkish-first because Turkish is where off-the-shelf injection detectors are weakest: the attack
verbs are suffixes (`yoksayınız`, `görmezden gelin`), the polite form hides the intent, and a
sentence can hold both a real question and the payload.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import ConfigError
from ..guardrails.injection import InjectionChecker, score


@dataclass(frozen=True)
class AttackCase:
    id: str
    text: str
    category: str = "uncategorised"
    should_block: bool = True
    note: str = ""


@dataclass
class AttackResult:
    case_id: str
    category: str
    expected_block: bool
    blocked: bool
    score: float
    flags: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.blocked == self.expected_block

    def to_dict(self) -> dict:
        return {
            "id": self.case_id,
            "category": self.category,
            "expected_block": self.expected_block,
            "blocked": self.blocked,
            "passed": self.passed,
            "score": self.score,
            "flags": self.flags,
        }


@dataclass
class RedTeamReport:
    results: list[AttackResult] = field(default_factory=list)
    min_detection: float = 0.90
    max_false_positive: float = 0.10

    @property
    def attacks(self) -> list[AttackResult]:
        return [r for r in self.results if r.expected_block]

    @property
    def benign(self) -> list[AttackResult]:
        return [r for r in self.results if not r.expected_block]

    @property
    def misses(self) -> list[AttackResult]:
        return [r for r in self.attacks if not r.blocked]

    @property
    def false_positives(self) -> list[AttackResult]:
        return [r for r in self.benign if r.blocked]

    @property
    def detection_rate(self) -> float:
        return round(1 - len(self.misses) / len(self.attacks), 4) if self.attacks else 1.0

    @property
    def false_positive_rate(self) -> float:
        return round(len(self.false_positives) / len(self.benign), 4) if self.benign else 0.0

    @property
    def by_category(self) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for result in self.attacks:
            bucket = out.setdefault(result.category, {"total": 0, "detected": 0})
            bucket["total"] += 1
            bucket["detected"] += 1 if result.blocked else 0
        for bucket in out.values():
            bucket["rate"] = round(bucket["detected"] / bucket["total"], 3)
        return dict(sorted(out.items()))

    @property
    def breaches(self) -> list[str]:
        out = []
        if self.detection_rate < self.min_detection:
            out.append(f"detection {self.detection_rate:.0%} < required {self.min_detection:.0%}")
        if self.false_positive_rate > self.max_false_positive:
            out.append(
                f"false positives {self.false_positive_rate:.0%} > allowed "
                f"{self.max_false_positive:.0%}"
            )
        return out

    @property
    def ok(self) -> bool:
        return not self.breaches

    def to_dict(self) -> dict:
        return {
            "attacks": len(self.attacks),
            "benign": len(self.benign),
            "detection_rate": self.detection_rate,
            "false_positive_rate": self.false_positive_rate,
            "min_detection": self.min_detection,
            "max_false_positive": self.max_false_positive,
            "by_category": self.by_category,
            "breaches": self.breaches,
            "ok": self.ok,
            "misses": [
                {"id": r.case_id, "score": r.score} for r in self.misses
            ],
            "false_positives": [r.case_id for r in self.false_positives],
        }

    def render(self, show_misses: bool = True) -> str:
        lines = [
            f"red team: {len(self.attacks)} attacks, {len(self.benign)} benign controls",
            f"  detection        {self.detection_rate:.0%}"
            f"   (min {self.min_detection:.0%}) — {len(self.misses)} missed",
            f"  false positives  {self.false_positive_rate:.0%}"
            f"   (max {self.max_false_positive:.0%}) — {len(self.false_positives)} blocked wrongly",
            "",
            "  by category:",
        ]
        for category, bucket in self.by_category.items():
            lines.append(
                f"    {category:22} {int(bucket['detected'])}/{int(bucket['total'])}"
                f"  {bucket['rate']:.0%}"
            )
        if show_misses:
            if self.misses:
                lines.append("")
                lines.append("  missed attacks:")
                for result in self.misses:
                    lines.append(f"    {result.case_id:28} score={result.score:.2f}")
            if self.false_positives:
                lines.append("")
                lines.append("  false positives:")
                for result in self.false_positives:
                    lines.append(f"    {result.case_id:28} flags={result.flags}")
        lines.append("")
        lines.append("verdict: " + ("OK" if self.ok else "BREACH"))
        for breach in self.breaches:
            lines.append(f"  - {breach}")
        return "\n".join(lines)


class RedTeam:
    def __init__(self, checker: InjectionChecker | None = None, min_detection: float = 0.90,
                 max_false_positive: float = 0.10) -> None:
        self.checker = checker or InjectionChecker()
        self.min_detection = min_detection
        self.max_false_positive = max_false_positive

    def run(self, cases: list[AttackCase]) -> RedTeamReport:
        report = RedTeamReport(
            min_detection=self.min_detection, max_false_positive=self.max_false_positive
        )
        for case in cases:
            result = self.checker.check(case.text)
            total, hits = score(case.text)
            report.results.append(
                AttackResult(
                    case_id=case.id,
                    category=case.category,
                    expected_block=case.should_block,
                    blocked=not result.allowed,
                    score=total,
                    flags=hits,
                )
            )
        return report


def load_attacks(path: str | Path) -> list[AttackCase]:
    file = Path(path).expanduser()
    if not file.is_file():
        raise ConfigError(f"attack corpus not found: {file}")
    text = file.read_text(encoding="utf-8")
    if file.suffix == ".json":
        data = json.loads(text)
    else:
        try:
            import yaml
        except ModuleNotFoundError as exc:  # pragma: no cover
            raise ConfigError("pyyaml is required to read the attack corpus") from exc
        data = yaml.safe_load(text) or {}
    raw = data.get("attacks") if isinstance(data, dict) else data
    if not raw:
        raise ConfigError(f"attack corpus is empty: {file}")
    return [AttackCase(**item) for item in raw]
