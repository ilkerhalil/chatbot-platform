"""Adopting a trace as a golden case — the incident -> regression loop."""

from __future__ import annotations

import pytest

from chatbot_platform.control.adopt import adopt_trace, append_case
from chatbot_platform.control.eval import Evaluator, load_cases
from chatbot_platform.errors import ChatbotError


def _trace(platform, principal, message: str = "Yıllık izin kaç gün?", assistant: str = "hr") -> str:
    return platform.engine.chat(assistant, message, principal).trace_id


def test_a_trace_becomes_a_case(platform, hr_user) -> None:
    adoption = adopt_trace(platform, _trace(platform, hr_user))
    assert adoption.case.assistant == "hr"
    assert adoption.case.question == "Yıllık izin kaç gün?"
    assert adoption.case.principal.user_id == hr_user.user_id
    assert adoption.case.principal.groups == ("hr",)


def test_only_cited_sources_are_adopted_and_deduplicated(platform, hr_user) -> None:
    adoption = adopt_trace(platform, _trace(platform, hr_user))
    assert adoption.case.expect_sources == ["filesystem://hr/izin-politikasi.md"]


def test_id_is_an_ascii_slug(platform, hr_user) -> None:
    case = adopt_trace(platform, _trace(platform, hr_user)).case
    assert case.id.startswith("adopted-hr-")
    assert all(c.isascii() and (c.isalnum() or c == "-") for c in case.id)


def test_operator_assertions_pass_through(platform, hr_user) -> None:
    adoption = adopt_trace(
        platform,
        _trace(platform, hr_user),
        case_id="hr-leave-exact",
        must_not_contain=["30 iş günü"],
        expect_contains=["20"],
        tags=["incident", "hr"],
    )
    assert adoption.case.id == "hr-leave-exact"
    assert adoption.case.must_not_contain == ["30 iş günü"]
    assert adoption.case.tags == ["incident", "hr"]


def test_restricted_trace_keeps_its_principal(platform, admin_user) -> None:
    trace = _trace(platform, admin_user, message="Kıdemli yazılım mühendisi maaş bandı nedir?")
    adoption = adopt_trace(platform, trace)
    assert adoption.case.principal.clearance == "restricted"
    assert "hr/ucret-bantlari.md" in " ".join(adoption.case.expect_sources)


def test_append_round_trips_through_the_loader(platform, hr_user, tmp_path) -> None:
    golden = tmp_path / "golden.yaml"
    adoption = adopt_trace(platform, _trace(platform, hr_user), must_not_contain=["30"])
    append_case(golden, adoption)

    cases = load_cases(golden)
    assert len(cases) == 1
    assert cases[0].id == adoption.case.id
    assert cases[0].must_not_contain == ["30"]
    assert cases[0].expect_sources == ["filesystem://hr/izin-politikasi.md"]


def test_append_preserves_what_was_already_there(platform, hr_user, tmp_path) -> None:
    golden = tmp_path / "golden.yaml"
    golden.write_text("# hand written header\n- id: existing\n  assistant: hr\n  question: q\n",
                      encoding="utf-8")
    append_case(golden, adopt_trace(platform, _trace(platform, hr_user)))
    text = golden.read_text(encoding="utf-8")
    assert "# hand written header" in text
    assert "id: existing" in text
    assert len(load_cases(golden)) == 2


def test_the_yaml_block_carries_the_trace_reference(platform, hr_user) -> None:
    trace = _trace(platform, hr_user)
    block = adopt_trace(platform, trace).to_yaml()
    assert trace in block
    assert "# adopted from trace" in block


def test_adopted_case_is_runnable(platform, hr_user) -> None:
    adoption = adopt_trace(platform, _trace(platform, hr_user))
    report = Evaluator(platform.engine, min_pass_rate=1.0).run([adoption.case])
    assert report.total == 1
    assert report.results[0].passed


def test_unknown_trace_raises(platform) -> None:
    with pytest.raises(ChatbotError):
        adopt_trace(platform, "tr_nope")


def test_json_shape(platform, hr_user) -> None:
    payload = adopt_trace(platform, _trace(platform, hr_user)).to_dict()
    assert payload["trace_id"].startswith("tr_")
    assert payload["case"]["assistant"] == "hr"
