"""Read-only queries behind the web pages."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any

from inventory_mcp import doubt, search
from inventory_mcp.config import local_timezone
from inventory_mcp.models import GONE, VALID_STATUSES
from inventory_mcp.rates import Rates
from inventory_mcp.store import alnum_key, split_tags, vendor_key

MAX_ROWS = 500
VIEWS = {"have": "I have", "gone": "Gone", "all": "All"}

# "Found" is when the scan archived the first invoice of an item, or when the
# item was added by hand.
_ITEMS = """
    SELECT i.*, f.found_at AS mailed_at, COALESCE(f.found_at, i.created_at) AS found_at
    FROM items AS i
    LEFT JOIN (
        SELECT l.item_id, MIN(v.created_at) AS found_at
        FROM (SELECT invoice_id, item_id FROM invoice_items
              UNION SELECT id, item_id FROM invoices WHERE item_id IS NOT NULL) AS l
        JOIN invoices AS v ON v.id = l.invoice_id AND v.source = 'email'
        GROUP BY l.item_id
    ) AS f ON f.item_id = i.id
"""
ORDERS = {
    "bought": "purchase_date", "found": "found_at", "category": "purchase_date", "price": "value",
}
"""Ways to list the items, with the column each one sorts by, highest first."""
NONE = "-"
"""Filter value for items that lack the property."""
FACETS = ("category", "tag", "shop", "year", "warranty", "status")
"""Filters that take several values and are offered with counts."""
SOON_DAYS = 60
NEW_DAYS = 30


def items(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every item, with what the filters need. A household has few enough."""
    today = date.today()
    rows = Rates(conn).add_values(conn.execute(_ITEMS))
    doubts = doubt.find(conn, rows, today)
    for row in rows:
        row["doubt"] = doubts[row["id"]].reason if row["id"] in doubts else None
        cover = None if row["status"] in GONE and row["status"] != "given away" else warranty(row, today)
        row["facets"] = {
            "category": [(row["category"] or "").lower() or NONE],
            "tag": split_tags(row["tags"]) or [NONE],
            "shop": [vendor_key(row["vendor"]) or NONE],
            "year": [(row["purchase_date"] or "")[:4] or NONE],
            "warranty": [cover["state"] if cover else NONE],
            "status": [row["status"]],
        }
    return rows


def in_view(rows: list[dict[str, Any]], view: str) -> list[dict[str, Any]]:
    """What the user has, what is gone, or all; ``count`` is the pieces to show."""
    return [
        {**row, "count": row["quantity"] if row["status"] in GONE else row["remaining"]}
        for row in rows if view == "all" or (row["status"] in GONE) == (view == "gone")
    ]


def state(item: dict[str, Any]) -> str:
    """What became of an item, in words."""
    if item["status"] == "given away" and item["given_to"]:
        return f"Given to {item['given_to']}"
    return "Removed" if item["status"] == "disposed" else str(item["status"]).capitalize()


def select(
    rows: list[dict[str, Any]], filters: dict[str, Any], *, skip: str = ""
) -> list[dict[str, Any]]:
    """Rows that match every filter, leaving out the one named ``skip``."""
    words = search.words(filters["q"])
    since = (datetime.now(timezone.utc) - timedelta(days=NEW_DAYS)).isoformat()
    low, high = filters["min"], filters["max"]

    def matches(row: dict[str, Any]) -> bool:
        for facet in FACETS:
            if facet != skip and filters[facet] and not set(row["facets"][facet]) & set(filters[facet]):
                return False
        if not search.has_words(row, words):
            return False
        if (low is not None or high is not None) and row["value"] is None:
            return False
        if low is not None and row["value"] < low or high is not None and row["value"] > high:
            return False
        if filters["doubt"] and not row["doubt"]:
            return False
        if filters["new"] and (row["found_at"] or "") < since:
            return False
        return not filters["missing"] or any(
            row[field] is None for field in ("price", "purchase_date", "vendor", "category")
        )

    return [row for row in rows if matches(row)]


def pieces(rows: list[dict[str, Any]]) -> int:
    return sum(row["count"] for row in rows)


def options(
    rows: list[dict[str, Any]], filters: dict[str, Any], facet: str
) -> list[dict[str, Any]]:
    """Values of a facet, with how many pieces each gives next to the other filters."""
    everything: Counter[str] = Counter()
    names: dict[str, Counter[str]] = {}
    for row in rows:
        for value in row["facets"][facet]:
            everything[value] += row["count"]
            name = row["vendor"] if facet == "shop" else value
            names.setdefault(value, Counter())[name or value] += 1
    now: Counter[str] = Counter()
    for row in select(rows, filters, skip=facet):
        now.update(dict.fromkeys(row["facets"][facet], row["count"]))
    if facet == "shop":
        order = sorted(everything, key=lambda v: (v == NONE, -everything[v], v))
    elif facet == "year":
        order = sorted(everything, reverse=True)  # NONE sorts below the digits
    elif facet in ("category", "tag"):
        order = sorted(everything, key=lambda v: (v == NONE, v == "other", v))
    else:
        known = ("soon", "running", "over", NONE) if facet == "warranty" else VALID_STATUSES
        order = [value for value in known if value in everything]
    return [
        {
            "value": value, "name": names[value].most_common(1)[0][0], "count": now[value],
            "on": value in filters[facet],
        }
        for value in order
    ]


def in_order(rows: list[dict[str, Any]], by: str) -> list[dict[str, Any]]:
    """Highest or newest first, rows without a value last; categories alphabetically."""
    column = ORDERS[by]
    rows = sorted(rows, key=lambda row: row["id"], reverse=True)
    blank = 0 if by == "price" else ""
    rows.sort(key=lambda row: blank if row[column] is None else row[column], reverse=True)
    rows.sort(key=lambda row: row[column] is None)
    if by == "category":
        rows.sort(key=lambda row: (
            row["category"] is None, row["facets"]["category"] == ["other"], row["facets"]["category"],
        ))
    return rows


def item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT * FROM ({_ITEMS}) WHERE id = ?", (item_id,)).fetchone()
    return Rates(conn).add_values([row])[0] if row else None


def _heading(row: dict[str, Any], by: str) -> str:
    if by == "category":
        return (row["category"] or "No category").capitalize()
    if by == "price":
        return "Highest price first"
    if not (value := row[ORDERS[by]]):
        return "Purchase date unknown"
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is not None:
        moment = moment.astimezone(local_timezone())
    return f"{moment:%B %Y}"


def same_things(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge repeated purchases of one thing, at the place of the first (newest).

    The same thing means the same model, or the same name if there is no model.
    Sold pieces stay apart from kept ones, and prices in different currencies too.
    """
    merged: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for row in rows:
        model = alnum_key(row["model"])
        what = (alnum_key(row["brand"]), model) if model else alnum_key(row["name"])
        # A name of symbols only has no key: keep such rows apart.
        key = (what or row["id"], row["status"], row["given_to"], row["currency"])
        merged.setdefault(key, []).append(row)
    result = []
    for purchases in merged.values():
        prices = [p["price"] for p in purchases if p["price"] is not None]
        result.append({
            **purchases[0],
            "purchases": purchases,
            "quantity": sum(p["quantity"] for p in purchases),
            "remaining": sum(p["remaining"] for p in purchases),
            "tags": split_tags(p["tags"] or "" for p in purchases),
            "price": round(sum(prices), 2) if prices else None,
            "value": sum(p["value"] or 0 for p in purchases),
        })
    return result


def sections(rows: list[dict[str, Any]], by: str) -> list[dict[str, Any]]:
    """Merged rows, already sorted, under months or categories."""
    found: dict[str, list[dict[str, Any]]] = {}
    things = same_things(rows)
    if by == "price":  # repeat buys count together
        things.sort(key=lambda row: row["value"] or 0, reverse=True)
    for row in things:
        found.setdefault(_heading(row, by), []).append(row)
    return [
        {"title": title, "rows": group, "totals": totals(group) if by == "category" else []}
        for title, group in found.items()
    ]


def totals(rows: list[dict[str, Any]]) -> list[tuple[float, str]]:
    """What was paid and not refunded: one sum, unless an exchange rate is missing."""
    sums: dict[str, float] = {}
    for row in rows:
        if row["value"] is not None and row["status"] != "returned":
            code = row["value_currency"] or ""
            sums[code] = sums.get(code, 0) + row["value"]
    return [(round(sums[code], 2), code) for code in sorted(sums)]


def warranty(row: dict[str, Any], today: date) -> dict[str, Any] | None:
    """How much of the warranty is used up, for the bar next to an item."""
    try:
        end = date.fromisoformat(row["warranty_until"])
    except (TypeError, ValueError):
        return None
    left = (end - today).days
    try:
        start = date.fromisoformat(row["purchase_date"])
        used = 100 * (today - start).days / max((end - start).days, 1)
    except (TypeError, ValueError):
        used = 100 if left < 0 else 0
    state = "over" if left < 0 else "soon" if left <= SOON_DAYS else "running"
    return {"used": round(min(max(used, 0), 100), 1), "state": state, "left": left}


def invoice(conn: sqlite3.Connection, invoice_id: Any) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    return dict(row) if row else None


def item_invoices(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT * FROM invoices WHERE item_id = :id
           OR id IN (SELECT invoice_id FROM invoice_items WHERE item_id = :id) ORDER BY id
        """,
        {"id": item_id},
    )
    return [dict(row) for row in rows]


def found_invoices(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Invoices found by the scan, newest first, with what became of each."""
    rows = conn.execute(
        f"""
        SELECT v.*,
            (SELECT p.id FROM pending AS p WHERE p.status = 'open' AND json_valid(p.payload_json)
                AND json_extract(p.payload_json, '$.invoice_id') = v.id) AS pending_id
        FROM invoices AS v WHERE v.source = 'email'
        ORDER BY v.created_at DESC, v.id DESC LIMIT {MAX_ROWS + 1}
        """
    ).fetchall()
    linked: dict[int, list[dict[str, Any]]] = {}
    for link in conn.execute(
        """
        SELECT l.invoice_id, i.id, i.name FROM items AS i
        JOIN (SELECT invoice_id, item_id FROM invoice_items
              UNION SELECT id, item_id FROM invoices WHERE item_id IS NOT NULL) AS l
          ON l.item_id = i.id ORDER BY i.id
        """
    ):
        linked.setdefault(link["invoice_id"], []).append({"id": link["id"], "name": link["name"]})
    return [
        {**dict(row), "items": linked.get(row["id"], []), "outcome": _outcome(row, linked)}
        for row in rows
    ]


def _outcome(row: sqlite3.Row, linked: dict[int, Any]) -> str:
    if row["id"] in linked:
        return "added"
    if row["pending_id"] is not None:
        return "waiting"
    if row["extracted_json"] is None:
        return "unread"
    try:
        outcome = json.loads(row["extracted_json"])["outcome"]
        if outcome in ("duplicate", "nothing", "returned"):
            return outcome
    except (ValueError, LookupError, TypeError):
        pass
    return "rejected"


def recent_runs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM scan_runs ORDER BY id DESC LIMIT 10")
    return [dict(row) for row in rows]


def people(conn: sqlite3.Connection) -> list[str]:
    """Everyone something was given to."""
    rows = conn.execute("SELECT DISTINCT given_to FROM items WHERE given_to IS NOT NULL ORDER BY 1")
    return [row["given_to"] for row in rows]


def tags(conn: sqlite3.Connection) -> list[str]:
    """Every tag in use."""
    rows = conn.execute("SELECT DISTINCT tags FROM items WHERE tags IS NOT NULL")
    return sorted({tag for row in rows for tag in split_tags(row["tags"])})
