"""Assistant configuration: the platform's unit of extension.

An assistant is a file. Adding a department is a PR, not a sprint — that is the
whole argument for a platform instead of a chatbot. The fingerprint makes the
version auditable: two configs that differ in any behaviour-relevant field cannot
share a fingerprint.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..errors import ConfigError
from ..gateway.router import TIERS
from ..models import DATA_CLASSES


@dataclass
class KnowledgeConfig:
    enabled: bool = True
    sources: list[str] = field(default_factory=lambda: ["filesystem"])
    top_k: int = 5
    min_score: float = 0.0


@dataclass
class GuardrailConfig:
    pii_mode: str = "redact"          # redact | block | off
    block_injection: bool = True
    require_citations: bool = True
    min_grounding: float = 0.25
    block_on_citation_failure: bool = False
    max_input_tokens: int = 4_000
    max_output_tokens: int = 600

    def __post_init__(self) -> None:
        # `pii_mode: off` is parsed by YAML 1.1 as the boolean False. Coerce it,
        # because the alternative is a validation error that reads like a typo.
        if isinstance(self.pii_mode, bool):
            if self.pii_mode is False:
                self.pii_mode = "off"
            else:
                raise ConfigError(
                    "guardrails.pii_mode: YAML parsed this as a boolean; quote the value "
                    '(pii_mode: "off")'
                )


@dataclass
class AssistantConfig:
    id: str
    name: str
    system_prompt: str
    description: str = ""
    version: int = 1
    data_class: str = "internal"
    tier: str = "standard"
    knowledge: KnowledgeConfig = field(default_factory=KnowledgeConfig)
    guardrails: GuardrailConfig = field(default_factory=GuardrailConfig)
    tools: list[str] = field(default_factory=list)
    fallback: list[str] = field(default_factory=list)
    owner: str = ""
    enabled: bool = True

    # -- validation -----------------------------------------------------
    def validate(self) -> list[str]:
        issues: list[str] = []
        if not self.id or not self.id.replace("-", "").isalnum():
            issues.append("id must be alphanumeric with dashes")
        if self.data_class not in DATA_CLASSES:
            issues.append(f"data_class must be one of {DATA_CLASSES}")
        if self.tier not in TIERS:
            issues.append(f"tier must be one of {TIERS}")
        if not self.system_prompt.strip():
            issues.append("system_prompt is empty")
        if self.knowledge.top_k < 1:
            issues.append("knowledge.top_k must be >= 1")
        if self.guardrails.pii_mode not in {"redact", "block", "off"}:
            issues.append("guardrails.pii_mode must be redact|block|off")
        return issues

    # -- identity -------------------------------------------------------
    def fingerprint(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]

    def to_dict(self) -> dict:
        data = asdict(self)
        data["fingerprint"] = self.fingerprint()
        return data

    @classmethod
    def from_dict(cls, data: dict, source: str = "") -> AssistantConfig:
        """Inverse of `to_dict` — used to rehydrate a stored config snapshot."""
        payload = dict(data)
        payload.pop("_comment", None)
        payload.pop("fingerprint", None)
        knowledge = KnowledgeConfig(**payload.pop("knowledge", {}) or {})
        guardrails = GuardrailConfig(**payload.pop("guardrails", {}) or {})
        known = {f for f in cls.__dataclass_fields__ if f not in {"knowledge", "guardrails"}}
        unknown = set(payload) - known
        if unknown:
            raise ConfigError(f"{source or 'config'}: unknown keys {sorted(unknown)}")
        return cls(knowledge=knowledge, guardrails=guardrails, **payload)


class AssistantRegistry:
    def __init__(self, assistants: dict[str, AssistantConfig] | None = None) -> None:
        self._assistants = dict(assistants or {})

    # -- construction ---------------------------------------------------
    @classmethod
    def from_dir(cls, path: str | Path) -> AssistantRegistry:
        root = Path(path)
        if not root.is_dir():
            raise ConfigError(f"assistants dir not found: {root}")
        registry = cls()
        for file in sorted(root.glob("*.y*ml")) + sorted(root.glob("*.json")):
            registry.add(load_assistant_file(file))
        if not registry._assistants:
            raise ConfigError(f"no assistant configs in {root}")
        return registry

    def add(self, config: AssistantConfig) -> AssistantRegistry:
        issues = config.validate()
        if issues:
            raise ConfigError(f"assistant {config.id!r}: " + "; ".join(issues))
        self._assistants[config.id] = config
        return self

    # -- access ---------------------------------------------------------
    def get(self, assistant_id: str) -> AssistantConfig:
        try:
            return self._assistants[assistant_id]
        except KeyError as exc:
            raise ConfigError(f"unknown assistant {assistant_id!r}") from exc

    def list(self) -> list[AssistantConfig]:
        return sorted(self._assistants.values(), key=lambda a: a.id)

    def check(self) -> dict[str, list[str]]:
        return {
            cfg.id: cfg.validate()
            for cfg in self._assistants.values()
            if cfg.validate()
        }


def _read(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(raw)
    try:
        import yaml
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise ConfigError("pyyaml required for .yaml configs (or use .json)") from exc
    data = yaml.safe_load(raw) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: config must be a mapping")
    return data


def load_assistant_file(path: str | Path) -> AssistantConfig:
    return AssistantConfig.from_dict(_read(Path(path)), source=str(path))
