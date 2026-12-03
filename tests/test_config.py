"""Configuration is code: it is validated, fingerprinted and diffable."""

from __future__ import annotations

import pytest

from chatbot_platform.control.registry import AssistantRegistry, load_assistant_file
from chatbot_platform.errors import ConfigError


def test_shipped_assistants_load(platform) -> None:
    assert {a.id for a in platform.assistants.list()} == {"hr", "support"}


def test_fingerprint_changes_with_a_behavioural_edit(root) -> None:
    base = load_assistant_file(root / "assistants" / "hr.yaml")
    changed = load_assistant_file(root / "assistants" / "hr.yaml")
    changed.system_prompt += " Ek kural."
    assert base.fingerprint() != changed.fingerprint()


def test_fingerprint_is_stable_for_the_same_file(root) -> None:
    a = load_assistant_file(root / "assistants" / "hr.yaml")
    b = load_assistant_file(root / "assistants" / "hr.yaml")
    assert a.fingerprint() == b.fingerprint()


def test_unknown_key_is_rejected(tmp_path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("id: x\nname: X\nsystem_prompt: hi\nnonsense: 1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_assistant_file(path)


def test_invalid_tier_is_rejected(tmp_path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("id: x\nname: X\nsystem_prompt: hi\ntier: turbo\n", encoding="utf-8")
    registry = AssistantRegistry()
    with pytest.raises(ConfigError):
        registry.add(load_assistant_file(path))


def test_missing_prompt_is_rejected(tmp_path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("id: x\nname: X\nsystem_prompt: ''\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        AssistantRegistry().add(load_assistant_file(path))


def test_config_check_report_is_empty_for_shipped_config(platform) -> None:
    assert platform.assistants.check() == {}


def test_scope_coverage_is_enforced(platform) -> None:
    from chatbot_platform.control.models import validate_scope_coverage

    assert validate_scope_coverage(platform.models, ["internal", "restricted"]) == []
