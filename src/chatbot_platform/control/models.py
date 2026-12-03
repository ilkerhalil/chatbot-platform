"""Model registry: which models exist, what data they may see, what they cost.

`data_scope` is the load-bearing field. A model that is not declared for
`restricted` data can never be selected for a request that touches restricted
content, no matter what the routing config says.
"""

from __future__ import annotations

from typing import Any

from ..errors import ConfigError
from ..gateway.pricing import PRICES
from ..gateway.router import ModelRegistry, ModelSpec


def load_model_registry(
    items: list[dict[str, Any]], providers: dict[str, dict[str, Any]] | None = None
) -> ModelRegistry:
    providers = providers or {}
    resolved: list[dict[str, Any]] = []
    for raw in items:
        item = dict(raw)
        provider = providers.get(item.get("provider", "openai")) or {}
        # Explicit value wins; otherwise inherit the provider's boundary. The
        # ModelSpec default ("external") is the fail-closed fallback, so an
        # undeclared provider can never receive restricted data.
        item.setdefault("boundary", provider.get("boundary", "external"))
        resolved.append(item)

    registry = ModelRegistry.from_list(resolved)
    for spec in registry.specs.values():
        if spec.name not in PRICES and (spec.price_input_per_1m or spec.price_output_per_1m):
            PRICES[spec.name] = (spec.price_input_per_1m, spec.price_output_per_1m)
    return registry


def describe(registry: ModelRegistry) -> list[dict[str, Any]]:
    rows = []
    for name in registry.names():
        spec: ModelSpec = registry.get(name)
        rows.append(
            {
                "model": name,
                "provider": spec.provider,
                "boundary": spec.boundary,
                "tier": spec.tier,
                "data_scope": list(spec.data_scope),
                "context_window": spec.context_window,
                "price_in_per_1m": spec.price_input_per_1m,
                "price_out_per_1m": spec.price_output_per_1m,
            }
        )
    return rows


def validate_scope_coverage(registry: ModelRegistry, required: list[str]) -> list[str]:
    """Every data class the platform claims to serve must have a **reachable** model.

    `reachable`, not `eligible`: a model that declares `restricted` but runs on an
    external provider does not count. That misconfiguration is exactly what this
    check exists to catch before a request does.
    """
    missing = []
    for cls in required:
        if not registry.reachable(cls):
            missing.append(cls)
    return missing


def assert_scope_coverage(registry: ModelRegistry, required: list[str]) -> None:
    missing = validate_scope_coverage(registry, required)
    if missing:
        raise ConfigError(
            "no reachable model for data class(es): "
            + ", ".join(missing)
            + " (a model must declare the class AND run on a boundary that class allows)"
        )
