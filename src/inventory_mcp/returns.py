"""Goods sent back: which items a credit note takes out of the inventory."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import date
from typing import Any

from inventory_mcp import store

RETURN_DAYS = 400
"""Most days between a purchase and its return."""
MAX_CANDIDATES = 30


def item_keys(name: str | None, model: str | None) -> set[str]:
    """What identifies a thing across documents of the same shop."""
    return {key for key in (store.alnum_key(name), store.alnum_key(model)) if len(key) >= 4}


def _owned(conn: sqlite3.Connection, vendor: str | None, day: str | None) -> list[dict[str, Any]]:
    """What the user still has from the shop, bought before ``day``; newest first."""
    shop = store.vendor_key(vendor)
    if not shop:
        return []
    rows = conn.execute(
        "SELECT * FROM items WHERE status IN ('active', 'broken') AND remaining > 0 "
        "ORDER BY purchase_date DESC, id DESC"
    )
    return [
        dict(row) for row in rows
        if store.vendor_key(row["vendor"]) == shop and _before(row["purchase_date"], day)
    ]


def _before(bought: str | None, returned: str | None) -> bool:
    try:
        days = (date.fromisoformat(returned) - date.fromisoformat(bought)).days
    except (TypeError, ValueError):
        return True  # unknown: let the user see it
    return 0 <= days <= RETURN_DAYS


def _matches(line: dict[str, Any], item: dict[str, Any]) -> bool:
    return bool(item_keys(line["name"], line.get("model")) & item_keys(item["name"], item["model"]))


def find(
    conn: sqlite3.Connection, credit: dict[str, Any], lines: list[dict[str, Any]], text: str | None
) -> list[tuple[int, int]] | None:
    """``(item id, pieces)`` for every returned line, or None unless all are certain.

    Certain: the credit note names the invoice, and each line fits exactly one
    item of it that the user still has, in name, pieces and price. A lower
    amount may be a price reduction, where the user keeps the thing.
    """
    text = store.alnum_key(text)
    if not text or not lines:
        return None
    bought: set[int] = set()
    for row in conn.execute("SELECT id, invoice_no FROM invoices WHERE invoice_no IS NOT NULL"):
        number = store.alnum_key(row["invoice_no"])
        if len(number) >= 5 and number in text:
            bought.update(store.linked_item_ids(conn, row["id"]))
    owned = [item for item in _owned(conn, credit.get("vendor"), credit.get("date")) if item["id"] in bought]
    found: dict[int, int] = {}
    for line in lines:
        fitting = [
            item for item in owned if item["id"] not in found and _matches(line, item)
            and _whole_price(line, item)
        ]
        if len(fitting) != 1:
            return None
        found[fitting[0]["id"]] = line["quantity"]
    return list(found.items())


def _whole_price(line: dict[str, Any], item: dict[str, Any]) -> bool:
    if line["price"] is None or item["price"] is None or line["quantity"] > item["remaining"]:
        return False
    paid = item["price"] * line["quantity"] / item["quantity"]
    return abs(line["price"] - paid) <= max(0.05, paid * 0.01) + 1e-9


_SHOWN = ("id", "name", "price", "currency", "remaining", "purchase_date")


def chosen(conn: sqlite3.Connection, ids: list[int]) -> list[dict[str, Any]]:
    """The items of a cancelled order that the user still has."""
    rows = (conn.execute("SELECT * FROM items WHERE id = ?", (i,)).fetchone() for i in ids)
    return [
        {key: row[key] for key in _SHOWN} | {"likely": True}
        for row in rows if row and row["status"] in ("active", "broken") and row["remaining"] > 0
    ]


def candidates(
    conn: sqlite3.Connection, credit: dict[str, Any], lines: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """What may have been sent back; ``likely`` are those the credit note names."""
    rows = [
        {key: item[key] for key in _SHOWN}
        | {"likely": any(_matches(line, item) for line in lines)}
        for item in _owned(conn, credit.get("vendor"), credit.get("date"))
    ]
    return sorted(rows, key=lambda row: not row["likely"])[:MAX_CANDIDATES]


def pieces(line_items: Iterable[dict[str, Any]], item: dict[str, Any]) -> int:
    """How many of the item went back: as the credit note says, else all."""
    line = next((line for line in line_items if _matches(line, item)), None)
    return min(line["quantity"], item["remaining"]) if line else item["remaining"]


def take_back(
    conn: sqlite3.Connection, item_id: int, count: int, number: str | None, *, cancelled: bool = False
) -> None:
    """Mark pieces of an item as returned, with a comment that says why."""
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        raise ValueError(f"item {item_id} not found")
    if item["status"] not in ("active", "broken") or not 1 <= count <= item["remaining"]:
        raise ValueError(f"item {item_id} is already gone")
    whole = count == item["remaining"]
    changes: dict[str, Any] = {"status": "returned"} if whole else {"remaining": item["remaining"] - count}
    why = f"credit note {number}" if number else "sent back to the shop"
    if cancelled:
        why = " ".join(filter(None, ("order", number, "cancelled or refunded by the shop")))
    changes["notes"] = store.with_comment(
        item["notes"], why,
        "returned" if whole else f"returned {count}",
    )
    store.update_item(conn, item_id, changes)
