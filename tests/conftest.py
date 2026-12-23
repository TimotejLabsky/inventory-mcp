"""Shared fixtures.

Every test runs against a temporary database (``INVENTORY_DB`` pointed at
``tmp_path``) — tests must never touch /data and must not need the network.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from inventory_mcp import db, rates


@pytest.fixture(autouse=True)
def settings_env(monkeypatch) -> None:
    """The same settings on every machine."""
    for name in ("DEFAULT_CURRENCY", "DEFAULT_WARRANTY_MONTHS", "SHOP_DOMAINS", "LITELLM_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TZ", "Europe/Berlin")
    monkeypatch.setenv("LLM_URL", "http://llm.test")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setattr(rates, "_download", lambda: pytest.fail("no network in tests"))


@pytest.fixture
def db_file(tmp_path, monkeypatch) -> Path:
    """Point INVENTORY_DB at a fresh tmp-path database and migrate it."""
    path = tmp_path / "inventory.db"
    monkeypatch.setenv(db.DB_ENV_VAR, str(path))
    db.migrate(path)
    return path
