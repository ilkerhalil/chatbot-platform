"""Policy engine — governance as data.

Two commands come out of this module:

* `policy test` — evaluates declarative requirements against the *configuration*
  and reports violations. It is what turns "our architecture says restricted data
  stays on-prem" into a check that runs before deploy.
* `policy diff` — compares the effective surface of two revisions and classifies
  every change as widening or narrowing. Think `terraform plan`, but the resource
  being planned is *reach*: which model may see which data class, which tool lost
  its approval gate, which guardrail got weaker.

Nothing here inspects request traffic. Policy is a property of the configuration,
which is why it can be reviewed in a pull request.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..actions.builtin import default_registry as default_tool_registry
from ..errors import ConfigError
from ..gateway.router import ModelRegistry, Router
from ..models import DATA_CLASSES, class_rank
from .models import load_model_registry
from .registry import AssistantConfig, AssistantRegistry

SEVERITIES = ("error", "warning")


# --------------------------------------------------------------------------- model
@dataclass(frozen=True)
class Requirement:
    id: str
    check: str
    params: dict[str, Any] = field(default_factory=dict)
    severity: str = "error"
    description: str = ""


@dataclass(frozen=True)
class Violation:
    subject: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"subject": self.subject, "message": self.message}


@dataclass
class RequirementResult:
    requirement: Requirement
    violations: list[Violation] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.violations

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.requirement.id,
            "check": self.requirement.check,
            "severity": self.requirement.severity,
            "passed": self.passed,
            "violations": [v.to_dict() for v in self.violations],
        }


@dataclass
class PolicyReport:
    results: list[RequirementResult] = field(default_factory=list)
    environment: str = "development"

    @property
    def errors(self) -> list[RequirementResult]:
        return [r for r in self.results if not r.passed and r.requirement.severity == "error"]

    @property
    def warnings(self) -> list[RequirementResult]:
        return [r for r in self.results if not r.passed and r.requirement.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "environment": self.environment,
            "ok": self.ok,
            "requirements": [r.to_dict() for r in self.results],
            "errors": len(self.errors),
            "warnings": len(self.warnings),
        }

    def render(self) -> str:
        lines: list[str] = []
        for result in self.results:
            mark = "PASS" if result.passed else result.requirement.severity.upper()
            lines.append(f"[{mark:7}] {result.requirement.id:34} {result.requirement.check}")
            for violation in result.violations:
                lines.append(f"          {violation.subject}: {violation.message}")
        lines.append("")
        lines.append(
            f"{len(self.results) - len(self.errors) - len(self.warnings)}/{len(self.results)} "
            f"requirements met — {len(self.errors)} error(s), {len(self.warnings)} warning(s)"
        )
        lines.append("verdict: " + ("PASS" if self.ok else "FAIL"))
        return "\n".join(lines)


# ------------------------------------------------------------------------ surface
@dataclass
class Surface:
    """The effective (not declared) configuration: what the system can actually do."""

    config: dict[str, Any]
    assistants: list[AssistantConfig]
    registry: ModelRegistry
    router: Router
    tools: list[Any]
    environment: str
    auth_mode: str

    def assistant(self, assistant_id: str) -> AssistantConfig | None:
        return next((a for a in self.assistants if a.id == assistant_id), None)

    def reach(self, assistant_id: str, data_class: str) -> list[str]:
        """Models an assistant can actually reach for a class (scope + boundary)."""
        assistant = self.assistant(assistant_id)
        if assistant is None:
            return []
        effective = data_class
        try:
            return [s.name for s in self.router.candidates(effective, assistant.tier)]
        except Exception:  # noqa: BLE001 - unreachable is a valid answer
            return []


def build_surface(config_path: str | Path) -> Surface:
    """Load a configuration without opening a database or a network connection."""
    path = Path(config_path).expanduser().resolve()
    if not path.is_file():
        raise ConfigError(f"config not found: {path}")
    config = _read_yaml(path)
    root = path.parent
    assistants = AssistantRegistry.from_dir(_resolve(root, config["assistants_dir"]))
    providers = dict(config.get("providers") or {})
    registry = load_model_registry(config["models"], providers)
    routing = config.get("routing") or {}
    router = Router(
        registry,
        fallback=list(routing.get("fallback") or []),
        tenant_overrides=dict(routing.get("tenant_overrides") or {}),
    )
    auth = config.get("auth") or {}
    auth_mode = str(auth.get("mode") or ("static_tokens" if config.get("tokens") else "dev"))
    return Surface(
        config=config,
        assistants=assistants.list(),
        registry=registry,
        router=router,
        tools=list(default_tool_registry(":memory:").tools.values()),
        environment=str(config.get("environment") or "development"),
        auth_mode=auth_mode,
    )


# ------------------------------------------------------------------------- checks
def _check_data_class_boundary(surface: Surface, params: dict) -> list[Violation]:
    classes = params.get("classes") or ["restricted"]
    allowed = tuple(params.get("boundaries") or ["on_prem"])
    out = []
    for spec in surface.registry.specs.values():
        for cls in classes:
            if spec.allows(cls) and spec.boundary not in allowed:
                out.append(
                    Violation(
                        f"model {spec.name}",
                        f"declares data_scope={cls} but runs on boundary={spec.boundary}; "
                        f"{cls} requires {', '.join(allowed)}",
                    )
                )
    return out


def _check_model_scope_cap(surface: Surface, params: dict) -> list[Violation]:
    boundary = params.get("boundary", "external")
    max_class = params.get("max_class", "internal")
    out = []
    for spec in surface.registry.specs.values():
        if spec.boundary != boundary:
            continue
        for cls in spec.data_scope:
            if class_rank(cls) > class_rank(max_class):
                out.append(
                    Violation(
                        f"model {spec.name}",
                        f"on boundary={boundary} declares {cls}, above the cap {max_class}",
                    )
                )
    return out


def _check_assistant_guardrails(surface: Surface, params: dict) -> list[Violation]:
    selector = params.get("assistants") or ["*"]
    out = []
    for assistant in surface.assistants:
        if "*" not in selector and assistant.id not in selector:
            continue
        g = assistant.guardrails
        subject = f"assistant {assistant.id}"
        if params.get("require_citations") and not g.require_citations:
            out.append(Violation(subject, "guardrails.require_citations must be true"))
        allowed_modes = params.get("pii_mode_in")
        if allowed_modes and g.pii_mode not in allowed_modes:
            out.append(
                Violation(subject, f"guardrails.pii_mode={g.pii_mode} not in {allowed_modes}")
            )
        floor = params.get("min_grounding_gte")
        if floor is not None and g.min_grounding < float(floor):
            out.append(
                Violation(
                    subject,
                    f"guardrails.min_grounding={g.min_grounding} below required {floor}",
                )
            )
        if params.get("block_on_citation_failure") and not g.block_on_citation_failure:
            out.append(Violation(subject, "guardrails.block_on_citation_failure must be true"))
        if params.get("max_input_tokens_lte") is not None:
            cap = int(params["max_input_tokens_lte"])
            if g.max_input_tokens > cap:
                out.append(
                    Violation(subject, f"guardrails.max_input_tokens={g.max_input_tokens} above {cap}")
                )
    return out


def _check_assistant_data_class_servable(surface: Surface, params: dict) -> list[Violation]:
    out = []
    for assistant in surface.assistants:
        if not surface.registry.reachable(assistant.data_class):
            out.append(
                Violation(
                    f"assistant {assistant.id}",
                    f"needs data_class={assistant.data_class} but no model is reachable for it",
                )
            )
    return out


def _check_tool_gate(surface: Surface, params: dict) -> list[Violation]:
    out = []
    for tool in surface.tools:
        if params.get("side_effect") and not tool.side_effect:
            continue
        if params.get("requires_approval") and not tool.requires_approval:
            out.append(
                Violation(f"tool {tool.name}", "side-effecting tool has requires_approval=false")
            )
        min_roles = int(params.get("allowed_roles_min", 0))
        if min_roles and len(tool.allowed_roles) < min_roles:
            out.append(
                Violation(
                    f"tool {tool.name}",
                    "allowed_roles is empty; a side effect must name who may approve it",
                )
            )
    return out


def _check_quota_present(surface: Surface, params: dict) -> list[Violation]:
    quota = surface.config.get("quota") or {}
    floor = int(params.get("min_daily_tokens", 1))
    budget = int(quota.get("daily_token_budget", 0) or 0)
    request_limit = int(quota.get("request_token_limit", 0) or 0)
    out = []
    if budget < floor:
        out.append(Violation("quota.daily_token_budget", f"{budget} < required {floor}"))
    if request_limit <= 0:
        out.append(Violation("quota.request_token_limit", "must be > 0"))
    return out


def _check_auth_mode(surface: Surface, params: dict) -> list[Violation]:
    forbid = params.get("forbid") or []
    if surface.environment in {"production", "prod"} and surface.auth_mode in forbid:
        return [
            Violation(
                "auth.mode",
                f"environment={surface.environment} must not use auth_mode={surface.auth_mode}",
            )
        ]
    return []


def _check_fallback_resolves(surface: Surface, params: dict) -> list[Violation]:
    out = []
    for name in (surface.config.get("routing") or {}).get("fallback") or []:
        if name not in surface.registry.specs:
            out.append(Violation("routing.fallback", f"unknown model {name!r}"))
    return out


CHECKS: dict[str, Callable[[Surface, dict], list[Violation]]] = {
    "data_class_boundary": _check_data_class_boundary,
    "model_scope_cap": _check_model_scope_cap,
    "assistant_guardrails": _check_assistant_guardrails,
    "assistant_data_class_servable": _check_assistant_data_class_servable,
    "tool_gate": _check_tool_gate,
    "quota_present": _check_quota_present,
    "auth_mode": _check_auth_mode,
    "fallback_resolves": _check_fallback_resolves,
}


# -------------------------------------------------------------------------- entry
def load_policy(path: str | Path) -> list[Requirement]:
    data = _read_yaml(Path(path).expanduser().resolve())
    requirements: list[Requirement] = []
    for item in data.get("requirements") or []:
        check = item.get("check", "")
        if check not in CHECKS:
            raise ConfigError(f"policy: unknown check {check!r} (known: {sorted(CHECKS)})")
        severity = item.get("severity", "error")
        if severity not in SEVERITIES:
            raise ConfigError(f"policy: severity must be one of {SEVERITIES}")
        requirements.append(
            Requirement(
                id=item["id"],
                check=check,
                params=dict(item.get("params") or {}),
                severity=severity,
                description=item.get("description", ""),
            )
        )
    if not requirements:
        raise ConfigError("policy: no requirements defined")
    return requirements


def evaluate(surface: Surface, requirements: list[Requirement]) -> PolicyReport:
    report = PolicyReport(environment=surface.environment)
    for requirement in requirements:
        violations = CHECKS[requirement.check](surface, requirement.params)
        report.results.append(RequirementResult(requirement, violations))
    return report


# --------------------------------------------------------------------------- diff
@dataclass(frozen=True)
class Change:
    area: str  # reach | tool | guardrail | quota | auth | assistant
    subject: str
    before: str
    after: str
    direction: str  # widening | narrowing | neutral
    note: str = ""

    @property
    def risky(self) -> bool:
        return self.direction == "widening"

    def to_dict(self) -> dict[str, str]:
        return {
            "area": self.area,
            "subject": self.subject,
            "before": self.before,
            "after": self.after,
            "direction": self.direction,
            "note": self.note,
        }


def _md_cell(value: str) -> str:
    """Keep a value inside a markdown table cell."""
    text = str(value).replace("|", "\\|").replace("\n", " ")
    return text if len(text) <= 120 else text[:117] + "…"


@dataclass
class PolicyDiff:
    changes: list[Change] = field(default_factory=list)
    base_ref: str = "base"
    head_ref: str = "HEAD"

    @property
    def widening(self) -> list[Change]:
        return [c for c in self.changes if c.direction == "widening"]

    @property
    def narrowing(self) -> list[Change]:
        return [c for c in self.changes if c.direction == "narrowing"]

    @property
    def ok(self) -> bool:
        return not self.widening

    def to_dict(self) -> dict[str, Any]:
        return {
            "base": self.base_ref,
            "head": self.head_ref,
            "ok": self.ok,
            "widening": len(self.widening),
            "narrowing": len(self.narrowing),
            "changes": [c.to_dict() for c in self.changes],
        }

    def render_markdown(self) -> str:
        """PR-comment form: a table, because that is what a reviewer scans."""
        head = f"**Policy diff** `{self.base_ref}` → `{self.head_ref}`"
        if not self.changes:
            return (
                f"{head}\n\nNo change to the security surface — reach, tool gates, "
                f"guardrails, quota and auth are identical.\n"
            )
        rows = ["| | change | before | after |", "|---|---|---|---|"]
        for change in sorted(self.changes, key=lambda c: (c.area, c.subject)):
            rows.append(
                "| {marker} | `{area}:{subject}` | {before} | {after} |".format(
                    marker="⚠️" if change.risky else "",
                    area=change.area,
                    subject=_md_cell(change.subject),
                    before=_md_cell(change.before or "∅"),
                    after=_md_cell(change.after or "∅"),
                )
            )
        verdict = "**REVIEW REQUIRED**" if not self.ok else "no widening"
        summary = (
            f"**{len(self.widening)} widening, {len(self.narrowing)} narrowing** — {verdict}"
        )
        return f"{head}\n\n" + "\n".join(rows) + f"\n\n{summary}\n"

    def render(self) -> str:
        if not self.changes:
            return f"policy diff {self.base_ref}..{self.head_ref}: no change"
        lines = [f"policy diff {self.base_ref}..{self.head_ref}", ""]
        symbol = {"widening": "~", "narrowing": "-", "neutral": " "}
        for change in sorted(self.changes, key=lambda c: (c.area, c.subject)):
            flag = "  ⚠ WIDENING" if change.risky else ""
            lines.append(
                f"  {symbol[change.direction]} {change.area}:{change.subject}"
                f"{flag}"
            )
            lines.append(f"      {change.before or '∅'} → {change.after or '∅'}")
        lines.append("")
        lines.append(
            f"{len(self.widening)} widening, {len(self.narrowing)} narrowing — "
            + ("REVIEW REQUIRED" if not self.ok else "no widening")
        )
        return "\n".join(lines)


def diff_surfaces(base: Surface, head: Surface) -> PolicyDiff:
    out: list[Change] = []

    # --- reach: (assistant, data_class) -> set of models
    for assistant in {a.id for a in base.assistants} | {a.id for a in head.assistants}:
        for cls in DATA_CLASSES:
            before = set(base.reach(assistant, cls))
            after = set(head.reach(assistant, cls))
            if before == after:
                continue
            added, removed = after - before, before - after
            if added:
                out.append(
                    Change("reach", f"{assistant}@{cls}", ", ".join(sorted(before)) or "∅",
                           ", ".join(sorted(after)), "widening", f"+{', '.join(sorted(added))}")
                )
            if removed:
                out.append(
                    Change("reach", f"{assistant}@{cls}", ", ".join(sorted(before)),
                           ", ".join(sorted(after)) or "∅", "narrowing",
                           f"-{', '.join(sorted(removed))}")
                )

    # --- tools
    base_tools = {t.name: t for t in base.tools}
    head_tools = {t.name: t for t in head.tools}
    for name in set(base_tools) | set(head_tools):
        b, h = base_tools.get(name), head_tools.get(name)
        if b and not h:
            out.append(Change("tool", name, "present", "removed", "narrowing"))
            continue
        if h and not b:
            direction = "widening" if h.side_effect else "neutral"
            out.append(Change("tool", name, "absent", "present", direction,
                              "new side effect" if h.side_effect else ""))
            continue
        if b.requires_approval != h.requires_approval:
            out.append(
                Change("tool", f"{name}.requires_approval", str(b.requires_approval),
                       str(h.requires_approval),
                       "widening" if b.requires_approval else "narrowing")
            )
        if set(b.allowed_roles) != set(h.allowed_roles):
            out.append(
                Change("tool", f"{name}.allowed_roles", ",".join(sorted(b.allowed_roles)) or "∅",
                       ",".join(sorted(h.allowed_roles)) or "∅",
                       "widening" if len(h.allowed_roles) < len(b.allowed_roles) else "narrowing")
            )

    # --- guardrails
    for assistant_id in {a.id for a in base.assistants} & {a.id for a in head.assistants}:
        bg = base.assistant(assistant_id).guardrails
        hg = head.assistant(assistant_id).guardrails
        if bg.pii_mode != hg.pii_mode:
            order = {"off": 0, "redact": 1, "block": 2}
            out.append(
                Change("guardrail", f"{assistant_id}.pii_mode", bg.pii_mode, hg.pii_mode,
                       "widening" if order[hg.pii_mode] < order[bg.pii_mode] else "narrowing")
            )
        if bg.require_citations != hg.require_citations:
            out.append(
                Change("guardrail", f"{assistant_id}.require_citations",
                       str(bg.require_citations), str(hg.require_citations),
                       "widening" if not hg.require_citations else "narrowing")
            )
        if bg.min_grounding != hg.min_grounding:
            out.append(
                Change("guardrail", f"{assistant_id}.min_grounding", str(bg.min_grounding),
                       str(hg.min_grounding),
                       "widening" if hg.min_grounding < bg.min_grounding else "narrowing")
            )
        if bg.block_on_citation_failure != hg.block_on_citation_failure:
            out.append(
                Change("guardrail", f"{assistant_id}.block_on_citation_failure",
                       str(bg.block_on_citation_failure), str(hg.block_on_citation_failure),
                       "widening" if not hg.block_on_citation_failure else "narrowing")
            )

    # --- quota / auth
    b_quota = int((base.config.get("quota") or {}).get("daily_token_budget", 0) or 0)
    h_quota = int((head.config.get("quota") or {}).get("daily_token_budget", 0) or 0)
    if b_quota != h_quota:
        out.append(
            Change("quota", "daily_token_budget", str(b_quota), str(h_quota),
                   "widening" if h_quota > b_quota else "narrowing")
        )
    if base.auth_mode != head.auth_mode:
        out.append(
            Change("auth", "mode", base.auth_mode, head.auth_mode,
                   "narrowing" if head.auth_mode == "oidc" else "widening")
        )

    return PolicyDiff(changes=out)


# ------------------------------------------------------------------------ helpers
def _read_yaml(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text)
    try:
        import yaml
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise ConfigError("pyyaml is required to read policy/config files") from exc
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping")
    return data


def _resolve(root: Path, value: str | Path) -> Path:
    candidate = Path(value).expanduser()
    return candidate if candidate.is_absolute() else (root / candidate)
