"""The user's categories: the saved ones and any other an item has."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from inventory_mcp.models import FOOD

OTHER = "other"
"""Where things go that fit nowhere else; it always exists."""
DEFAULT_YEARS = 10
MAX_CATEGORIES = 100
MAX_NAME = 50
MAX_DESCRIPTION = 200


def clean(name: str | None) -> str:
    return " ".join((name or "").split()).lower()


def listing(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every category by name, "other" last: description, years and number of purchases."""
    found = {
        row["name"]: {**dict(row), "items": 0} for row in conn.execute("SELECT * FROM categories")
    }
    found.setdefault(OTHER, {"name": OTHER, "description": None, "years": DEFAULT_YEARS, "items": 0})
    for row in conn.execute("SELECT category, COUNT(*) AS n FROM items GROUP BY category"):
        if name := clean(row["category"]):
            blank = {"name": name, "description": None, "years": DEFAULT_YEARS, "items": 0}
            found.setdefault(name, blank)["items"] += row["n"]
    return sorted(found.values(), key=lambda c: (c["name"] == OTHER, c["name"]))


def described(conn: sqlite3.Connection) -> dict[str, str | None]:
    """Name and description of what the model may choose from."""
    return {c["name"]: c["description"] for c in listing(conn) if c["name"] != FOOD}


def _rename(conn: sqlite3.Connection, old: str, new: str) -> int:
    """Move items and what waits for approval; return the number of items."""
    ids = [row["id"] for row in conn.execute("SELECT id, category FROM items")
           if clean(row["category"]) == old]
    conn.executemany("UPDATE items SET category = ? WHERE id = ?", [(new, id) for id in ids])
    for row in conn.execute("SELECT id, payload_json FROM pending WHERE status = 'open'").fetchall():
        payload = json.loads(row["payload_json"])
        waiting = [i for i in payload.get("items") or [] if clean(i.get("category")) == old]
        for item in waiting:
            item["category"] = new
        if waiting:
            conn.execute("UPDATE pending SET payload_json = ? WHERE id = ?",
                         (json.dumps(payload, ensure_ascii=False), row["id"]))
    return len(ids)


def save(
    conn: sqlite3.Connection, name: str, *, new_name: str | None = None, **details: Any
) -> dict[str, Any]:
    """Add a category or change the one there is. ``details``: description, years.

    A new name that is taken merges the two: the other one keeps its details.
    """
    name, new = clean(name), clean(new_name)
    known = {c["name"]: c for c in listing(conn)}
    for text in filter(None, (name, new)):
        if len(text) > MAX_NAME or not text.isprintable():
            raise ValueError(f"a category name has at most {MAX_NAME} characters")
        if text == FOOD:
            raise ValueError(f"{FOOD!r} is reserved: such things are not kept in the inventory")
    if not name:
        raise ValueError("a category needs a name")
    if name not in known:
        if new:
            raise ValueError(f"there is no category {name!r}; there are: {', '.join(known)}")
        if len(known) >= MAX_CATEGORIES:
            raise ValueError(f"there can be at most {MAX_CATEGORIES} categories")
    if "description" in details:
        text = " ".join((details["description"] or "").split())
        if len(text) > MAX_DESCRIPTION:
            raise ValueError(f"a description has at most {MAX_DESCRIPTION} characters")
        details["description"] = text or None
    years = details.get("years")
    if years is not None and (isinstance(years, bool) or not isinstance(years, int) or not 1 <= years <= 100):
        raise ValueError("years must be a whole number from 1 to 100")

    entry = {**known.get(name, {"description": None, "years": DEFAULT_YEARS}), **details}
    if new and new != name:
        if name == OTHER:
            raise ValueError(f"{OTHER!r} cannot be renamed")
        _rename(conn, name, new)
        conn.execute("DELETE FROM categories WHERE name = ?", (name,))
        if new in known:
            entry = known[new]
        name = new
    conn.execute(
        "INSERT OR REPLACE INTO categories (name, description, years) VALUES (?, ?, ?)",
        (name, entry["description"], entry["years"]),
    )
    return next(c for c in listing(conn) if c["name"] == name)


def remove(conn: sqlite3.Connection, name: str, move_to: str = OTHER) -> int:
    """Delete a category; its items go to another one. Returns how many moved."""
    name, target = clean(name), clean(move_to)
    known = {c["name"] for c in listing(conn)}
    if name == OTHER:
        raise ValueError(f"{OTHER!r} cannot be removed")
    for text in (name, target):
        if text not in known:
            raise ValueError(f"there is no category {text!r}; there are: {', '.join(sorted(known))}")
    if name == target:
        raise ValueError("choose another category for its items")
    moved = _rename(conn, name, target)
    conn.execute("DELETE FROM categories WHERE name = ?", (name,))
    return moved
