"""The publish gate itself: a regression must turn into a non-zero exit."""

from __future__ import annotations

from dataclasses import replace

from chatbot_platform.control.eval import Evaluator, GoldenCase, load_cases


def test_golden_set_passes_on_the_shipped_config(platform, root) -> None:
    cases = load_cases(root / "evals" / "golden.yaml")
    report = Evaluator(platform.engine, min_pass_rate=0.9).run(cases)
    failures = [(r.case_id, r.failures) for r in report.results if not r.passed]
    assert report.ok, failures
    assert report.total == len(cases)


def test_regression_breaks_the_gate(platform, root) -> None:
    cases = load_cases(root / "evals" / "golden.yaml")
    broken = [
        replace(cases[0], expect_contains=["99 iş günü"]),
        replace(cases[1], expect_sources=["filesystem://yok/boyle-bir-belge.md"]),
    ]
    report = Evaluator(platform.engine, min_pass_rate=1.0).run(broken)
    assert not report.ok
    assert all(not r.passed for r in report.results)


def test_acl_case_fails_if_filtering_is_disabled(platform, root) -> None:
    """If the ACL predicate ever stops working, this case must go red."""
    cases = load_cases(root / "evals" / "golden.yaml")
    salary_cases = [c for c in cases if c.id == "salary-blocked-for-sales"]
    assert salary_cases
    report = Evaluator(platform.engine, min_pass_rate=1.0).run(salary_cases)
    assert report.ok


def test_empty_golden_set_is_a_config_error(tmp_path) -> None:
    import pytest as _pytest

    from chatbot_platform.errors import ConfigError

    path = tmp_path / "empty.yaml"
    path.write_text("[]", encoding="utf-8")
    with _pytest.raises(ConfigError):
        load_cases(path)


def test_case_dataclass_defaults() -> None:
    case = GoldenCase(id="x", assistant="hr", question="q")
    assert case.expect_sources == []
    assert case.principal.user_id == "eval"
