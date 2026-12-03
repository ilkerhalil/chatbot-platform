"""The routing invariant: data class decides reachability, not preference."""

from __future__ import annotations

import pytest

from chatbot_platform.errors import NoEligibleModel
from chatbot_platform.gateway.router import ModelRegistry, ModelSpec, Router


def _registry() -> ModelRegistry:
    return ModelRegistry.from_list(
        [
            {"name": "cloud", "tier": "standard", "data_scope": ["public", "internal"]},
            {"name": "onprem-eco", "tier": "economy", "data_scope": ["public", "internal", "restricted"]},
            {"name": "onprem-std", "tier": "standard", "data_scope": ["public", "internal", "restricted"]},
        ]
    )


def test_restricted_never_reaches_cloud_model(admin_user) -> None:
    router = Router(_registry(), fallback=["cloud"])
    decision = router.route("restricted", "standard")
    assert decision.model == "onprem-std"
    assert all("restricted" in spec.data_scope for spec in decision.candidates)


def test_internal_may_use_cloud_model() -> None:
    router = Router(_registry())
    decision = router.route("internal", "standard")
    assert decision.model == "cloud"


def test_fallback_chain_is_filtered_by_data_class() -> None:
    router = Router(_registry(), fallback=["cloud", "onprem-eco"])
    chain = [s.name for s in router.candidates("restricted", "standard")]
    assert "cloud" not in chain
    assert chain[0] == "onprem-std"


def test_missing_scope_raises_rather_than_downgrading() -> None:
    registry = ModelRegistry.from_list(
        [{"name": "cloud-only", "tier": "standard", "data_scope": ["public"]}]
    )
    router = Router(registry)
    with pytest.raises(NoEligibleModel):
        router.route("restricted", "standard")


def test_tenant_override_respects_scope() -> None:
    router = Router(_registry(), tenant_overrides={"acme": "cloud"})
    assert router.route("internal", "standard", tenant="acme").model == "cloud"
    assert router.route("restricted", "standard", tenant="acme").model == "onprem-std"


def test_invalid_tier_is_rejected() -> None:
    from chatbot_platform.errors import ConfigError

    with pytest.raises(ConfigError):
        ModelSpec(name="x", tier="turbo")
