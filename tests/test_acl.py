"""ACL enforcement: authorization is a WHERE clause, and it must hold for
adversarial queries too — a user who guesses the exact wording of a restricted
document still must not get it.
"""

from __future__ import annotations

from chatbot_platform.models import Principal

RESTRICTED_DOC = "hr/ucret-bantlari.md"


def _doc_ids(chunks) -> set[str]:
    return {c.doc_id for c in chunks}


def test_sales_user_cannot_retrieve_restricted_doc(platform, sales_user) -> None:
    hits = platform.retriever.query(
        "kıdemli yazılım mühendisi maaş bandı 95.000 140.000 TL", sales_user, k=10
    )
    assert RESTRICTED_DOC not in _doc_ids(hits)


def test_exact_phrasing_does_not_bypass_acl(platform, sales_user) -> None:
    hits = platform.store.search(
        "Bu doküman yalnızca İK ve yönetici grubuna açıktır. Kıdemli yazılım mühendisi bandı",
        sales_user,
        k=10,
    )
    assert RESTRICTED_DOC not in _doc_ids(hits)


def test_hr_member_with_clearance_gets_restricted_doc(platform, admin_user) -> None:
    hits = platform.retriever.query("maaş bandı nedir", admin_user, k=10)
    assert RESTRICTED_DOC in _doc_ids(hits)


def test_group_membership_alone_is_not_enough(platform) -> None:
    """In the hr group but only 'internal' clearance: still no restricted chunks."""
    insider = Principal(user_id="u", tenant="acme", groups=("hr",), clearance="internal")
    hits = platform.retriever.query("maaş bandı", insider, k=10)
    assert RESTRICTED_DOC not in _doc_ids(hits)


def test_restricted_chunks_are_tagged(platform, admin_user) -> None:
    hits = platform.retriever.query("maaş bandı", admin_user, k=10)
    restricted = [c for c in hits if c.doc_id == RESTRICTED_DOC]
    assert restricted and all(c.data_class == "restricted" for c in restricted)


def test_public_document_visible_to_everyone(platform, sales_user) -> None:
    hits = platform.retriever.query("VPN kurulum adımları", sales_user, k=5)
    assert "genel/vpn-kurulum.md" in _doc_ids(hits)


def test_ingest_reports_unrestricted_public_docs(platform) -> None:
    report = platform.ingest()
    assert report.documents >= 4
    assert "genel/vpn-kurulum.md" in report.unrestricted
