"""Dataclasses and validation helpers shared by the tools."""

from __future__ import annotations

import os
import sqlite3
from calendar import monthrange
from dataclasses import dataclass
from datetime import date

VALID_STATUSES: tuple[str, ...] = ("active", "broken", "used up", "given away", "sold", "returned", "disposed")
"""Allowed ``items.status`` values."""
GONE: tuple[str, ...] = ("used up", "given away", "sold", "returned", "disposed")
"""Statuses of things that are no longer there."""

CATEGORIES: tuple[str, ...] = (
    "computers", "phones and tablets", "tv and audio", "home appliances", "kitchen",
    "furniture", "lighting and electrical", "electronic components", "tools", "garden", "car and bike",
    "sports and outdoor", "clothing", "health and beauty", "toys and games", "books",
    "office", "household supplies", "other",
)
"""What a new inventory starts with; from then on the ``categories`` table counts."""

FOOD = "food and drink"
"""What the model calls things to eat and drink; they are not added to the inventory."""

MAX_QUANTITY = 100_000
MAX_TAGS = 30
MAX_TAG_LENGTH = 50


def default_currency() -> str:
    """Currency of items added without one: ``DEFAULT_CURRENCY``, else EUR."""
    return (os.environ.get("DEFAULT_CURRENCY") or "EUR").strip().upper()


def default_warranty_months() -> int:
    """``DEFAULT_WARRANTY_MONTHS``, else 24 (the legal minimum in the EU); 0 means none."""
    raw = (os.environ.get("DEFAULT_WARRANTY_MONTHS") or "24").strip()
    if not raw.isdecimal() or int(raw) > 1200:
        raise ValueError(f"DEFAULT_WARRANTY_MONTHS must be 0 to 1200, got {raw!r}")
    return int(raw)


ITEM_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "category",
    "brand",
    "model",
    "serial",
    "purchase_date",
    "price",
    "currency",
    "vendor",
    "warranty_until",
    "location",
    "status",
    "ref",
    "notes",
    "created_at",
    "updated_at",
    "quantity",
    "tags",
    "remaining",
    "given_to",
    "kept_on",
)
"""Column order of the ``items`` table, for schema tests."""


def parse_iso_date(value: str | None, field: str) -> str | None:
    """Validate an ISO ``YYYY-MM-DD`` date string; return it unchanged.

    Raises ``ValueError`` naming the field when the value is not a valid date.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string, got {type(value).__name__}")
    try:
        parsed = date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"{field} is not a valid ISO date (YYYY-MM-DD): {value!r}") from exc
    return parsed.isoformat()


def add_months(start: str, months: int) -> str:
    """ISO date ``months`` after ``start``, clamped to the end of a shorter month."""
    first = date.fromisoformat(start)
    years, month0 = divmod(first.month - 1 + months, 12)
    year, month = first.year + years, month0 + 1
    try:
        return date(year, month, min(first.day, monthrange(year, month)[1])).isoformat()
    except ValueError as exc:
        raise ValueError(f"{start} plus {months} months is out of range") from exc


def default_warranty(purchase_date: str) -> str | None:
    """Warranty end when the invoice states none; None if there is no default."""
    months = default_warranty_months()
    return add_months(purchase_date, months) if months else None


@dataclass
class Item:
    """One row of the ``items`` table."""

    name: str
    id: int | None = None
    category: str | None = None
    brand: str | None = None
    model: str | None = None
    serial: str | None = None
    purchase_date: str | None = None
    price: float | None = None
    currency: str = "EUR"
    vendor: str | None = None
    warranty_until: str | None = None
    location: str | None = None
    status: str = "active"
    ref: str | None = None
    notes: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    quantity: int = 1
    tags: str | None = None
    remaining: int = 1
    given_to: str | None = None
    kept_on: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Item:
        """Build an Item from a ``sqlite3.Row`` of the items table."""
        return cls(**{name: row[name] for name in ITEM_COLUMNS})

    def to_dict(self) -> dict[str, object]:
        """Serialize to a plain dict (JSON-ready) for tool results."""
        return {name: getattr(self, name) for name in ITEM_COLUMNS}
