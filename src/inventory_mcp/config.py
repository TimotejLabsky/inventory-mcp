"""Configuration: environment variables and ``accounts.yaml``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from inventory_mcp import db

DEFAULT_TOKENS_FILE = "/data/secrets/gmail-tokens.json"
DEFAULT_ACCOUNTS_FILE = "/data/accounts.yaml"
DEFAULT_SCAN_CRON = "15 3 * * *"


class ConfigError(ValueError):
    """Configuration is missing or invalid; the message is safe to show."""


def local_timezone(env: Mapping[str, str] | None = None) -> ZoneInfo:
    """Zone for the nightly scan and for dates on the pages: ``TZ``, else UTC."""
    name = ((os.environ if env is None else env).get("TZ") or "").strip() or "UTC"
    try:
        return ZoneInfo(name)
    except (ValueError, OSError, KeyError) as exc:  # not found is a KeyError
        raise ConfigError(f"TZ is not a known time zone: {name!r}") from exc


def owner_names(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """``OWNER_NAMES``: how invoices name the user; empty switches that check off."""
    raw = (os.environ if env is None else env).get("OWNER_NAMES") or ""
    return tuple(name.strip() for name in raw.split(",") if name.strip())


@dataclass(frozen=True)
class Settings:
    """Deployment settings read from the environment."""

    db_path: Path
    gmail_tokens_file: Path
    accounts_file: Path
    scan_cron: str
    backfill_days: int
    """How far back a mailbox is searched."""
    shop_domains: tuple[str, ...]
    """Senders whose PDFs are always taken, besides the built-in shops."""
    backfill_max_messages: int
    """Upper bound on messages examined by a backfill or resync."""
    backfill_step_days: int = 365
    """Old mail is fetched in steps of this length, newest first."""
    order_emails: bool = True
    """Also read emails about orders that come without a PDF."""
    archive_dir: Path | None = None
    """Where documents are kept after a scan; None: they stay next to the database."""

    @property
    def data_dir(self) -> Path:
        """Directory holding the database and the invoice archive."""
        return self.db_path.parent

    @property
    def invoices_dir(self) -> Path:
        """Where new documents are saved first."""
        return self.data_dir / "invoices"


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ConfigError(f"{name} must be a positive integer, got {raw!r}")
    return value


def _switch(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if raw in ("", "1", "true", "yes", "on"):
        return True if raw else default
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _folder(env: Mapping[str, str], name: str) -> Path | None:
    raw = (env.get(name) or "").strip()
    if raw and not Path(raw).is_absolute():
        raise ConfigError(f"{name} must be an absolute path, got {raw!r}")
    return Path(raw) if raw else None


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Read settings from ``env`` (default ``os.environ``); empty means default."""
    env = os.environ if env is None else env
    return Settings(
        db_path=db.db_path(dict(env)),
        gmail_tokens_file=Path(env.get("GMAIL_TOKENS_FILE") or DEFAULT_TOKENS_FILE),
        accounts_file=Path(env.get("ACCOUNTS_FILE") or DEFAULT_ACCOUNTS_FILE),
        scan_cron=(env.get("SCAN_CRON") or "").strip() or DEFAULT_SCAN_CRON,
        backfill_days=_positive_int(env, "SCAN_BACKFILL_DAYS", 365),
        shop_domains=tuple(
            d.strip().lower().lstrip("@.")
            for d in (env.get("SHOP_DOMAINS") or "").split(",")
            if d.strip(" @.")
        ),
        backfill_max_messages=_positive_int(env, "SCAN_BACKFILL_MAX_MESSAGES", 2000),
        backfill_step_days=_positive_int(env, "SCAN_BACKFILL_STEP_DAYS", 365),
        order_emails=_switch(env, "SCAN_ORDER_EMAILS", True),
        archive_dir=_folder(env, "INVOICES_DIR"),
    )


@dataclass(frozen=True)
class Account:
    """One mailbox from ``accounts.yaml``."""

    name: str
    email: str
    enabled: bool = True
    from_domains: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


def _string_list(entry: Mapping[str, Any], key: str, where: str) -> tuple[str, ...]:
    value = entry.get(key)
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{where}: {key} must be a list of strings")
    # An empty pattern would match every message.
    return tuple(v.strip() for v in value if v.strip())


def _parse_account(entry: Any, index: int) -> Account:
    where = f"accounts[{index}]"
    if not isinstance(entry, dict):
        raise ConfigError(f"{where} must be a mapping")
    values = {}
    for key in ("name", "email"):
        value = entry.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{where}: {key} is required")
        values[key] = value.strip()
    enabled = entry.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{where}: enabled must be true or false")
    return Account(
        name=values["name"],
        email=values["email"].lower(),
        enabled=enabled,
        from_domains=tuple(
            d.lower().lstrip("@.") for d in _string_list(entry, "from_domains", where)
        ),
        keywords=_string_list(entry, "keywords", where),
        exclude=_string_list(entry, "exclude", where),
    )


def load_accounts(path: Path) -> list[Account]:
    """Parse ``accounts.yaml``; raises :class:`ConfigError` when unusable."""
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"accounts file not found: {path}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read accounts file {path}: {type(exc).__name__}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"accounts file {path} is not valid YAML") from exc
    entries = document.get("accounts") if isinstance(document, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f"accounts file {path} has no 'accounts' list")
    accounts = [_parse_account(entry, i) for i, entry in enumerate(entries)]
    for attr in ("name", "email"):
        if len({getattr(a, attr).lower() for a in accounts}) != len(accounts):
            raise ConfigError(f"accounts file {path}: duplicate account {attr}")
    return accounts
