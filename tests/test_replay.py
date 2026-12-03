"""Replay: a stored trace re-run against a snapshot, a new config, or a model."""

from __future__ import annotations

from dataclasses import replace

import pytest

from chatbot_platform.control.registry import KnowledgeConfig
from chatbot_platform.control.replay import Replayer
from chatbot_platform.errors import ChatbotError, NoEligibleModel


def _chat(platform, principal, assistant="hr", message="Yıllık izin kaç gün?") -> str:
    return platform.engine.chat(assistant, message, principal).trace_id


def test_replay_is_stable_without_changes(platform, hr_user) -> None:
    trace_id = _chat(platform, hr_user)
    report = Replayer(platform).replay(trace_id)
    assert report.same_prompt
    assert report.chunk_overlap == 1.0
    assert report.stable, report.render()


def test_replay_uses_the_stored_config_snapshot(platform, hr_user) -> None:
    trace_id = _chat(platform, hr_user)
    # Move the live config forward; the replay must still use the old one.
    platform.assistants.get("hr").knowledge.top_k = 1
    report = Replayer(platform).replay(trace_id)
    assert "snapshot" in report.config_source
    assert report.stable


def test_replay_detects_a_chunking_change(platform, hr_user) -> None:
    trace_id = _chat(platform, hr_user)
    current = platform.assistants.get("hr")
    variant = replace(current, knowledge=KnowledgeConfig(top_k=1, sources=["filesystem"]))
    report = Replayer(platform).replay(trace_id, config=variant)
    assert report.after["retrieved"] == 1
    assert not report.stable
    assert "BEHAVIOUR CHANGED" in report.render()


def test_replay_can_pin_a_model(platform, hr_user) -> None:
    trace_id = _chat(platform, hr_user)
    report = Replayer(platform).replay(trace_id, model="gpt-4o-mini")
    assert report.after["model"] == "gpt-4o-mini"
    assert report.after["boundary"] == "external"
    assert report.after["egress_tokens"] > 0


def test_replay_cannot_pin_a_cloud_model_for_restricted_data(platform, admin_user) -> None:
    trace_id = _chat(platform, admin_user, message="Kıdemli yazılım mühendisi maaş bandı nedir?")
    before = platform.tracer.get(trace_id)
    assert before["boundary"] == "on_prem"
    with pytest.raises(NoEligibleModel):
        Replayer(platform).replay(trace_id, model="gpt-4o-mini")


def test_replay_of_unknown_trace_raises(platform) -> None:
    with pytest.raises(ChatbotError):
        Replayer(platform).replay("tr_doesnotexist")


def test_replay_report_serialises(platform, hr_user) -> None:
    trace_id = _chat(platform, hr_user)
    payload = Replayer(platform).replay(trace_id).to_dict()
    assert payload["delta"]["stable"] is True
    assert payload["before"]["prompt_hash"]
    assert payload["after"]["chunk_ids"]


def test_trace_stores_principal_and_prompt(platform, hr_user) -> None:
    trace_id = _chat(platform, hr_user)
    row = platform.tracer.get(trace_id)
    assert '"hr"' in row["principal_json"]
    assert row["prompt_hash"]
    assert row["chunk_ids"] != "[]"
    assert row["answer_text"]
