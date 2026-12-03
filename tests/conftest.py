"""Shared fixtures.

Tests run against the **shipped** `platform.yaml` and `knowledge/` tree, with the
deterministic fake provider. That is deliberate: a test suite that builds its own
config cannot catch a broken config.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from chatbot_platform.models import Principal  # noqa: E402
from chatbot_platform.runtime import Platform  # noqa: E402


@pytest.fixture(scope="session")
def root() -> Path:
    return ROOT


@pytest.fixture()
def platform(tmp_path):
    instance = Platform.load(ROOT / "platform.yaml", db_path=tmp_path / "chatbot.db", offline=True)
    instance.ingest()
    yield instance
    instance.close()


@pytest.fixture()
def hr_user() -> Principal:
    return Principal(
        user_id="hr-user", tenant="acme", roles=("user",), groups=("hr",), clearance="internal"
    )


@pytest.fixture()
def sales_user() -> Principal:
    return Principal(
        user_id="sales-user", tenant="acme", roles=("user",), groups=("sales",),
        clearance="internal",
    )


@pytest.fixture()
def admin_user() -> Principal:
    return Principal(
        user_id="admin", tenant="acme", roles=("admin", "approver", "user"),
        groups=("hr", "managers"), clearance="restricted",
    )
