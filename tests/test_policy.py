"""Policy engine: requirements proven against the config, and surface diffing."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from chatbot_platform.control.policy import (
    build_surface,
    diff_surfaces,
    evaluate,
    load_policy,
)
from chatbot_platform.errors import ConfigError


def _project(tmp_path: Path, config_edit=None, assistant_edit=None) -> Path:
    """Copy the shipped config into a temp dir so a test can mutate it."""
    shutil.copy(ROOT / "platform.yaml", tmp_path / "platform.yaml")
    shutil.copytree(ROOT / "assistants", tmp_path / "assistants")
    if config_edit:
        path = tmp_path / "platform.yaml"
        path.write_text(config_edit(path.read_text(encoding="utf-8")), encoding="utf-8")
    if assistant_edit:
        for file in (tmp_path / "assistants").glob("*.yaml"):
            file.write_text(assistant_edit(file.name, file.read_text(encoding="utf-8")),
                            encoding="utf-8")
    return tmp_path / "platform.yaml"


ROOT = Path(__file__).resolve().parents[1]


def test_shipped_policy_passes_on_shipped_config() -> None:
    surface = build_surface(ROOT / "platform.yaml")
    report = evaluate(surface, load_policy(ROOT / "policy.yaml"))
    failures = [
        (r.requirement.id, [v.message for v in r.violations])
        for r in report.results
        if not r.passed
    ]
    assert report.ok, failures


def test_surface_does_not_open_a_database() -> None:
    surface = build_surface(ROOT / "platform.yaml")
    assert {a.id for a in surface.assistants} == {"hr", "support"}
    assert surface.auth_mode == "static_tokens"


def test_external_model_declaring_restricted_is_a_violation(tmp_path) -> None:
    config = _project(
        tmp_path,
        config_edit=lambda text: text.replace(
            "    data_scope: [public, internal]\n    context_window: 128000",
            "    data_scope: [public, internal, restricted]\n    context_window: 128000",
            1,
        ),
    )
    report = evaluate(build_surface(config), load_policy(ROOT / "policy.yaml"))
    assert not report.ok
    ids = {r.requirement.id for r in report.results if not r.passed}
    assert "restricted-stays-on-prem" in ids
    assert "external-models-capped-at-internal" in ids


def test_boundary_label_alone_grants_nothing(tmp_path) -> None:
    """Flipping a provider to `on_prem` must not widen reach by itself — the model
    still has to declare the class. This is the difference between a label and a
    capability."""
    base = build_surface(ROOT / "platform.yaml")
    config = _project(
        tmp_path,
        config_edit=lambda text: text.replace(
            "    api_key_env: OPENAI_API_KEY\n    timeout: 60\n    boundary: external",
            "    api_key_env: OPENAI_API_KEY\n    timeout: 60\n    boundary: on_prem",
        ),
    )
    diff = diff_surfaces(base, build_surface(config))
    assert diff.changes == [], diff.render()


def test_boundary_flip_with_scope_widening_is_caught(tmp_path) -> None:
    """The dangerous combination: a cloud provider relabelled on-prem *and* a model
    scope widened to restricted."""

    def edit(text: str) -> str:
        text = text.replace(
            "    api_key_env: OPENAI_API_KEY\n    timeout: 60\n    boundary: external",
            "    api_key_env: OPENAI_API_KEY\n    timeout: 60\n    boundary: on_prem",
        )
        return text.replace(
            "    tier: reasoning\n    data_scope: [public, internal]",
            "    tier: reasoning\n    data_scope: [public, internal, restricted]",
        )

    base = build_surface(ROOT / "platform.yaml")
    head = build_surface(_project(tmp_path, config_edit=edit))
    diff = diff_surfaces(base, head)
    assert not diff.ok
    assert any(c.area == "reach" and "@restricted" in c.subject for c in diff.widening)


def test_guardrail_weakening_is_widening(tmp_path) -> None:
    base = build_surface(ROOT / "platform.yaml")
    config = _project(
        tmp_path,
        assistant_edit=lambda name, text: text.replace(
            "  require_citations: true", "  require_citations: false"
        ) if name == "hr.yaml" else text,
    )
    diff = diff_surfaces(base, build_surface(config))
    subjects = {c.subject for c in diff.widening}
    assert "hr.require_citations" in subjects
    assert not diff.ok


def test_guardrail_strengthening_is_narrowing(tmp_path) -> None:
    """Never encode a config literal in a test: the floor is tuned over time.

    The first version of this test hard-coded `min_grounding: 0.10`, so the day
    someone changed the shipped value the test silently compared a surface with
    itself and failed in CI instead of here.
    """
    base = build_surface(ROOT / "platform.yaml")
    strict = build_surface(
        _project(
            tmp_path,
            assistant_edit=lambda name, text: re.sub(
                r"min_grounding: [0-9.]+", "min_grounding: 0.95", text, count=1
            ) if name == "hr.yaml" else text,
        )
    )
    diff = diff_surfaces(base, strict)
    assert any(
        c.subject == "hr.min_grounding" and c.direction == "narrowing" for c in diff.changes
    )
    assert diff.ok


def test_removing_an_approval_gate_is_widening(monkeypatch) -> None:
    from dataclasses import replace

    from chatbot_platform.actions.builtin import create_ticket_tool

    base = build_surface(ROOT / "platform.yaml")
    head = build_surface(ROOT / "platform.yaml")

    def loosen(surface):
        surface.tools = [
            replace(t, requires_approval=False) if t.name == "create_ticket" else t
            for t in surface.tools
        ]
        return surface

    diff = diff_surfaces(base, loosen(head))
    assert any(c.subject == "create_ticket.requires_approval" and c.risky for c in diff.changes)
    assert not diff.ok
    assert create_ticket_tool(":memory:").requires_approval is True


def test_no_change_means_no_diff() -> None:
    surface = build_surface(ROOT / "platform.yaml")
    diff = diff_surfaces(surface, build_surface(ROOT / "platform.yaml"))
    assert diff.changes == []
    assert diff.ok
    assert "no change" in diff.render()


def test_unknown_check_is_rejected(tmp_path) -> None:
    policy = tmp_path / "p.yaml"
    policy.write_text("version: 1\nrequirements:\n  - id: x\n    check: magic\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_policy(policy)


def test_report_json_shape() -> None:
    surface = build_surface(ROOT / "platform.yaml")
    report = evaluate(surface, load_policy(ROOT / "policy.yaml"))
    payload = report.to_dict()
    assert payload["ok"] is True
    assert payload["errors"] == 0
    assert len(payload["requirements"]) == len(report.results)
