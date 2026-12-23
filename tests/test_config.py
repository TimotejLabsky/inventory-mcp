"""Environment settings and accounts.yaml parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from inventory_mcp.config import ConfigError, load_accounts, load_settings, local_timezone


def test_defaults_and_empty_values() -> None:
    settings = load_settings({"SHOP_DOMAINS": "", "SCAN_CRON": " "})
    assert settings.db_path == Path("/data/inventory.db")
    assert settings.invoices_dir == Path("/data/invoices")
    assert settings.gmail_tokens_file == Path("/data/secrets/gmail-tokens.json")
    assert settings.accounts_file == Path("/data/accounts.yaml")
    assert settings.shop_domains == ()
    assert settings.scan_cron == "15 3 * * *"


def test_shop_domains() -> None:
    settings = load_settings({"SHOP_DOMAINS": " Shop.example, @other.example ,,"})
    assert settings.shop_domains == ("shop.example", "other.example")


def test_timezone() -> None:
    assert local_timezone({}).key == "UTC"
    assert local_timezone({"TZ": "Europe/Berlin"}).key == "Europe/Berlin"
    with pytest.raises(ConfigError, match="TZ"):
        local_timezone({"TZ": "Mars/Base"})


@pytest.mark.parametrize("value", ["0", "-3", "many"])
def test_bad_backfill_days(value: str) -> None:
    with pytest.raises(ConfigError, match="SCAN_BACKFILL_DAYS"):
        load_settings({"SCAN_BACKFILL_DAYS": value})


def test_load_accounts(tmp_path: Path) -> None:
    path = tmp_path / "accounts.yaml"
    path.write_text(
        "accounts:\n"
        "  - {name: a, email: A@Example.com, from_domains: ['@Shop.example'], exclude: ['', x]}\n"
        "  - {name: b, email: b@example.com, enabled: false, keywords: null}\n"
    )
    a, b = load_accounts(path)
    assert (a.email, a.enabled, a.from_domains, a.exclude) == (
        "a@example.com", True, ("shop.example",), ("x",),
    )
    assert (b.enabled, b.keywords) == (False, ())


def test_example_file_is_valid() -> None:
    example = Path(__file__).parent.parent / "config" / "accounts.example.yaml"
    assert [a.name for a in load_accounts(example)] == ["personal"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "accounts: []",
        "accounts: [oops",
        "accounts: [{name: a}]",
        "accounts: [{name: a, email: a@x.example, enabled: 'no'}]",
        "accounts: [{name: a, email: a@x.example, keywords: word}]",
        "accounts: [{name: a, email: a@x.example}, {name: b, email: A@x.example}]",
    ],
)
def test_invalid_accounts(tmp_path: Path, text: str) -> None:
    path = tmp_path / "accounts.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError):
        load_accounts(path)


def test_missing_accounts_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_accounts(tmp_path / "nope.yaml")
