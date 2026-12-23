"""Orders that were cancelled or refunded, as told by an email without a credit note.

The email only makes the app ask: the user says whether the goods came after all.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from inventory_mcp import approvals, db, returns, store

logger = logging.getLogger(__name__)

REASON = "the shop cancelled or refunded this order"

_TOKEN = re.compile(r"[^\W_][\w./-]*")
_SHORT_NUMBER = re.compile(
    r"(?:objedn\w*|order|bestell\w*)(?:\b(?:č|c|no|nr)\.|[^\n\d.!?]){0,30}(\d{2,5})\b", re.IGNORECASE
)
_DATE = re.compile(r"\b\d{1,2}[./-] ?\d{1,2}[./-] ?\d{2,4}\b|\b\d{4}-\d\d-\d\d\b")


def check() -> int:
    """Ask about every cancelled order that is waiting or in the inventory; count them."""
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT * FROM cancellations AS c WHERE NOT EXISTS "
            "(SELECT 1 FROM pending AS p WHERE p.id = c.pending_id) ORDER BY date, id"
        ).fetchall()
    asked = 0
    for row in rows:
        try:
            text = Path(row["text_path"]).read_text(encoding="utf-8")
            with db.connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                asked += _ask(conn, row, text)
        except Exception:  # one odd email must not keep the others waiting
            logger.exception("cancellation %s could not be checked", row["id"])
    return asked


def _ask(conn: sqlite3.Connection, email: sqlite3.Row, text: str) -> bool:
    for order in _orders(conn, email, text):
        filed = _filed(conn, order)
        if filed["id"] != order["id"] and _ordered_again(conn, email, order, filed):
            continue
        before = conn.execute(
            "SELECT p.id FROM cancellations AS c JOIN pending AS p ON p.id = c.pending_id "
            "WHERE c.invoice_id = ? LIMIT 1", (filed["id"],),
        ).fetchone()
        if before:  # shops send several emails about one refund
            _link(conn, email, filed, before["id"])
            return False
        waiting = approvals.find_pending(conn, filed["id"], open_only=True)
        if waiting:
            reasons = "; ".join(part for part in (REASON, waiting["reason"]) if part)
            conn.execute("UPDATE pending SET reason = ? WHERE id = ?", (reasons, waiting["id"]))
            _link(conn, email, filed, waiting["id"])
            return True
        items = [
            dict(item) for i in store.linked_item_ids(conn, filed["id"])
            if (item := conn.execute("SELECT * FROM items WHERE id = ?", (i,)).fetchone())
            and item["status"] in ("active", "broken") and item["remaining"] > 0
        ]
        if items:
            _link(conn, email, filed, _question(conn, email, order, filed, items))
            return True
    return False


def _link(conn: sqlite3.Connection, email: sqlite3.Row, order: sqlite3.Row, pending_id: int) -> None:
    conn.execute("UPDATE cancellations SET invoice_id = ?, pending_id = ? WHERE id = ?",
                 (order["id"], pending_id, email["id"]))


def _question(
    conn: sqlite3.Connection, email: sqlite3.Row, order: sqlite3.Row, filed: sqlite3.Row,
    items: list[dict[str, Any]],
) -> int:
    record = {"outcome": "pending", "extraction": None, "issues": [REASON], "duplicate_of": None}
    # Without a number and a total, it can never look like a copy of the order.
    invoice_id = conn.execute(
        "INSERT INTO invoices (source, account, vendor, date, pdf_path, extracted_json, dedupe_key, created_at) "
        "VALUES ('email', ?, ?, ?, ?, ?, ?, ?)",
        (email["account"], filed["vendor"], email["date"], email["text_path"], json.dumps(record),
         f"gmail:{email['mailbox']}:{email['message_id']}:cancellation", store.now_iso()),
    ).lastrowid
    return approvals.add_pending(conn, approvals.RETURN, {
        "invoice_id": invoice_id,
        "invoice": {"vendor": filed["vendor"], "invoice_no": order["invoice_no"], "date": email["date"],
                    "total": None, "currency": filed["currency"]},
        "items": [],
        "returned": [{"name": item["name"], "model": item["model"], "quantity": item["remaining"],
                      "price": item["price"]} for item in items],
        "cancelled_items": [item["id"] for item in items],
    }, REASON, None)


def _orders(conn: sqlite3.Connection, email: sqlite3.Row, text: str) -> list[sqlite3.Row]:
    """Documents whose number the email names, the latest before it first."""
    plain = _DATE.sub(" ", text)
    named = {store.alnum_key(token) for token in _TOKEN.findall(plain)}
    short = set(_SHORT_NUMBER.findall(plain))
    shop = store.alnum_key(".".join(email["shop"].split(".")[-2:-1]))
    found = []
    for row in conn.execute("SELECT * FROM invoices WHERE invoice_no IS NOT NULL"):
        numbers = {store.alnum_key(row["invoice_no"])}
        numbers |= {key for part in re.split(r"[/,;\s]+", row["invoice_no"])
                    if len(key := store.alnum_key(part)) >= 6}
        vendor = store.vendor_key(row["vendor"])
        same_shop = len(shop) >= 3 and len(vendor) >= 3 and (shop in vendor or vendor in shop)
        if not any(
            number in named and (len(number) >= 8 or len(number) >= 6 and same_shop)
            or same_shop and number in short for number in numbers
        ):
            continue
        try:
            days = (date.fromisoformat(email["date"]) - date.fromisoformat(row["date"])).days
        except (TypeError, ValueError):
            days = returns.RETURN_DAYS
        if -1 <= days <= returns.RETURN_DAYS:
            found.append((days, -row["id"], row))
    return [row for *_, row in sorted(found, key=lambda entry: entry[:2])]


def _ordered_again(
    conn: sqlite3.Connection, email: sqlite3.Row, order: sqlite3.Row, filed: sqlite3.Row
) -> bool:
    """Whether the goods came with another order of the same shop that was not cancelled."""
    domain = ".".join(email["shop"].split(".")[-2:])
    others = {
        row["part_id"].rpartition(":")[2] for row in conn.execute(
            "SELECT a.part_id FROM gmail_attachments AS a JOIN invoices AS i ON i.id = a.invoice_id "
            "WHERE i.id != ? AND substr(a.part_id, 1, ?) = ? "
            "AND json_extract(i.extracted_json, '$.duplicate_of.invoice_id') = ?",
            (order["id"], len(f"order:{domain}:"), f"order:{domain}:", filed["id"]),
        )
    }
    others.discard(store.alnum_key(order["invoice_no"]))
    for row in conn.execute("SELECT text_path FROM cancellations WHERE shop = ?", (email["shop"],)):
        path = Path(row["text_path"])
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        others = {number for number in others if number not in text}
    return bool(others)


def _filed(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
    """The document that brought the items, if this one only repeats it."""
    seen = set()
    while row["id"] not in seen and not store.linked_item_ids(conn, row["id"]):
        seen.add(row["id"])
        try:
            twin = json.loads(row["extracted_json"])["duplicate_of"]["invoice_id"]
        except (ValueError, LookupError, TypeError):
            break
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (twin,)).fetchone() or row
    return row
