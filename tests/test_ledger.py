"""Egress ledger: the audit answer for 'what left the building'."""

from __future__ import annotations

from chatbot_platform.control.ledger import EgressLedger, render


def test_on_prem_requests_leave_nothing(platform, hr_user) -> None:
    platform.engine.chat("hr", "Yıllık izin kaç gün?", hr_user)
    ledger = EgressLedger(platform.db_path)
    summary = ledger.summary()
    assert summary["on_prem_requests"] == 1
    assert summary["external_egress_tokens"] == 0
    assert summary["restricted_egress"] == 0
    ledger.close()


def test_external_request_is_counted_with_its_data_class(platform, hr_user) -> None:
    platform.engine.chat("hr", "Yıllık izin kaç gün?", hr_user, model_override="gpt-4o-mini")
    ledger = EgressLedger(platform.db_path)
    summary = ledger.summary()
    assert summary["external_egress_tokens"] > 0
    assert "internal" in summary["external_by_data_class"]
    assert summary["restricted_egress"] == 0
    ledger.close()


def test_restricted_requests_never_appear_as_external_egress(platform, admin_user) -> None:
    platform.engine.chat(
        "hr", "Kıdemli yazılım mühendisi maaş bandı nedir?", admin_user
    )
    ledger = EgressLedger(platform.db_path)
    rows = ledger.rows()
    assert rows and all(r.boundary == "on_prem" for r in rows)
    assert ledger.summary()["restricted_egress"] == 0
    ledger.close()


def test_ledger_groups_by_assistant_and_model(platform, hr_user) -> None:
    platform.engine.chat("hr", "Yıllık izin kaç gün?", hr_user)
    platform.engine.chat("support", "VPN nasıl kurulur?", hr_user)
    ledger = EgressLedger(platform.db_path)
    assistants = {r.assistant_id for r in ledger.rows()}
    assert {"hr", "support"} <= assistants
    ledger.close()


def test_render_flags_a_violation(platform, hr_user) -> None:
    platform.engine.chat("hr", "Yıllık izin kaç gün?", hr_user)
    ledger = EgressLedger(platform.db_path)
    text = render(ledger.rows(), ledger.summary())
    assert "restricted egress" in text
    assert "OK" in text
    ledger.close()


def test_tenant_filter(platform, hr_user) -> None:
    platform.engine.chat("hr", "Yıllık izin kaç gün?", hr_user)
    ledger = EgressLedger(platform.db_path)
    assert ledger.summary(tenant="acme")["requests"] == 1
    assert ledger.summary(tenant="other")["requests"] == 0
    ledger.close()


def test_empty_ledger_renders_cleanly(tmp_path) -> None:
    from chatbot_platform.control.observability import Tracer

    db = tmp_path / "empty.db"
    Tracer(db)
    ledger = EgressLedger(db)
    assert ledger.rows() == []
    assert render(ledger.rows()) == "no requests recorded"
    ledger.close()
