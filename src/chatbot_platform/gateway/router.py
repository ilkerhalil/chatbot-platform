"""Policy-based model routing.

The invariant this module enforces: **a request's data class decides which
models are reachable.** A `restricted` request can never be routed to a model
whose `data_scope` does not include `restricted` — there is no "fall back to the
cloud anyway" path.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..errors import ConfigError, NoEligibleModel
from ..models import DATA_CLASSES

TIERS: tuple[str, ...] = ("economy", "standard", "reasoning")
BOUNDARIES: tuple[str, ...] = ("on_prem", "external")

# The boundary a data class requires. Restricted content may only be processed
# on infrastructure the institution controls; "external" is the default for any
# provider that does not declare otherwise, so an undeclared provider fails closed.
_REQUIRED_BOUNDARY = {"restricted": "on_prem"}


@dataclass(frozen=True)
class ModelSpec:
    name: str
    provider: str = "openai"  # openai-compatible endpoint key
    tier: str = "standard"
    data_scope: tuple[str, ...] = ("public", "internal")
    boundary: str = "external"
    context_window: int = 32_768
    description: str = ""
    price_input_per_1m: float = 0.0
    price_output_per_1m: float = 0.0

    def __post_init__(self) -> None:
        if self.tier not in TIERS:
            raise ConfigError(f"model {self.name!r}: unknown tier {self.tier!r}")
        for cls in self.data_scope:
            if cls not in DATA_CLASSES:
                raise ConfigError(f"model {self.name!r}: unknown data class {cls!r}")
        if self.boundary not in BOUNDARIES:
            raise ConfigError(f"model {self.name!r}: unknown boundary {self.boundary!r}")

    def allows(self, data_class: str) -> bool:
        return data_class in self.data_scope

    def reachable_for(self, data_class: str) -> bool:
        """Declared scope AND the boundary that class requires."""
        if not self.allows(data_class):
            return False
        required = _REQUIRED_BOUNDARY.get(data_class)
        return required is None or self.boundary == required


@dataclass
class ModelRegistry:
    specs: dict[str, ModelSpec] = field(default_factory=dict)

    @classmethod
    def from_list(cls, items: list[dict]) -> ModelRegistry:
        reg = cls()
        for item in items:
            spec = ModelSpec(**item)
            if spec.name in reg.specs:
                raise ConfigError(f"duplicate model name {spec.name!r}")
            reg.specs[spec.name] = spec
        if not reg.specs:
            raise ConfigError("model registry is empty")
        return reg

    def get(self, name: str) -> ModelSpec:
        try:
            return self.specs[name]
        except KeyError as exc:
            raise ConfigError(f"unknown model {name!r}") from exc

    def eligible(self, data_class: str) -> list[ModelSpec]:
        """Models that *declare* the class. Use `reachable` for routing decisions."""
        return [s for s in self.specs.values() if s.allows(data_class)]

    def reachable(self, data_class: str) -> list[ModelSpec]:
        return [s for s in self.specs.values() if s.reachable_for(data_class)]

    def names(self) -> list[str]:
        return sorted(self.specs)


@dataclass(frozen=True)
class RouteDecision:
    spec: ModelSpec
    reason: str
    candidates: tuple[ModelSpec, ...] = ()

    @property
    def model(self) -> str:
        return self.spec.name


class Router:
    """Chooses a model tier, then an ordered fallback chain.

    `route()` answers "which model first"; `candidates()` answers "and if that
    one fails". Both are filtered by data class, which is why a cloud model can
    never appear in the chain of a restricted request.
    """

    def __init__(
        self,
        registry: ModelRegistry,
        fallback: list[str] | None = None,
        tenant_overrides: dict[str, str] | None = None,
    ) -> None:
        self.registry = registry
        self.fallback = list(fallback or [])
        self.tenant_overrides = dict(tenant_overrides or {})

    def candidates(
        self,
        data_class: str,
        tier: str,
        tenant: str = "default",
        extra_fallback: list[str] | None = None,
    ) -> list[ModelSpec]:
        eligible = self.registry.reachable(data_class)
        if not eligible:
            raise NoEligibleModel(
                f"no model is reachable for data class {data_class!r}; "
                "add a model whose data_scope includes it and whose provider boundary satisfies it"
            )
        ordered: list[ModelSpec] = []
        seen: set[str] = set()

        def push(spec: ModelSpec) -> None:
            if spec.name not in seen:
                ordered.append(spec)
                seen.add(spec.name)

        override = self.tenant_overrides.get(tenant)
        if override and override in self.registry.specs:
            spec = self.registry.get(override)
            if spec.reachable_for(data_class):
                push(spec)

        for spec in eligible:
            if spec.tier == tier:
                push(spec)

        for name in extra_fallback or []:
            spec = self.registry.specs.get(name)
            if spec and spec.reachable_for(data_class):
                push(spec)

        for name in self.fallback:
            spec = self.registry.specs.get(name)
            if spec and spec.reachable_for(data_class):
                push(spec)

        # last resort: anything eligible, cheapest tier first
        for spec in sorted(eligible, key=lambda s: TIERS.index(s.tier)):
            push(spec)

        return ordered

    def route(
        self,
        data_class: str,
        tier: str = "standard",
        tenant: str = "default",
        extra_fallback: list[str] | None = None,
    ) -> RouteDecision:
        chain = self.candidates(data_class, tier, tenant, extra_fallback)
        first = chain[0]
        if first.tier == tier:
            reason = f"tier={tier} matched for data_class={data_class}"
        else:
            reason = f"no {tier} model allowed for data_class={data_class}; fell back to {first.tier}"
        return RouteDecision(spec=first, reason=reason, candidates=tuple(chain))

    def pin(self, name: str, data_class: str, reason: str = "pinned") -> RouteDecision:
        """Force one model. Used by replay/A-B runs — and it still refuses an
        unreachable model, so a replay cannot quietly widen the boundary."""
        spec = self.registry.get(name)
        if not spec.reachable_for(data_class):
            raise NoEligibleModel(
                f"{name!r} is not reachable for data_class={data_class!r} "
                f"(boundary={spec.boundary}); refusing to pin it"
            )
        return RouteDecision(spec=spec, reason=reason, candidates=(spec,))
