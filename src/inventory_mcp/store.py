"""Validated writes to items and invoices, shared by the MCP tools, the
extraction pipeline and the approval queue.

Validators raise ``ValueError``; the tools turn that into a tool error.
Functions taking a connection never commit: the caller owns the transaction.
"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timezone
from typing import Any

from inventory_mcp.models import (
    GONE,
    MAX_QUANTITY,
    MAX_TAG_LENGTH,
    MAX_TAGS,
    VALID_STATUSES,
    default_currency,
    default_warranty,
    parse_iso_date,
)

ITEM_FIELDS: tuple[str, ...] = (
    "name", "category", "brand", "model", "serial", "purchase_date", "price",
    "currency", "vendor", "warranty_until", "location", "status", "ref", "notes", "quantity",
    "tags", "remaining", "given_to", "kept_on",
)
"""Item columns a caller may write."""

REQUIRED_ITEM_FIELDS = frozenset({"name", "currency", "status", "quantity", "remaining"})
"""Item columns that cannot be cleared."""

INVOICE_FIELDS: tuple[str, ...] = ("vendor", "invoice_no", "date", "total", "currency")

_LEGAL_SUFFIX = re.compile(
    r"[\s,]+(?:spol\.?\s*s\s*r\.?\s*o|s\.?\s*r\.?\s*o|a\.?\s*s|gmbh|ltd|inc|llc|k\.\s*s)\.?\s*$"
)


def now_iso() -> str:
    """Current UTC timestamp as an ISO string, for the ``*_at`` columns."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(value: Any, field: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{field} must be a string, got {type(value).__name__}")
    return value


def _amount(value: Any, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number, got {type(value).__name__}")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{field} must be >= 0, got {value}")
    return value


def _currency(value: Any) -> str:
    code = (_text(value, "currency") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", code):
        raise ValueError(f"currency must be a 3-letter ISO code, got {value!r}")
    return code


def split_tags(value: str | Iterable[str] | None) -> list[str]:
    """Tags from ``"b, A"`` or a list: lower case, each once, alphabetical."""
    parts = [value] if isinstance(value, str) else list(value or [])
    if not all(isinstance(part, str) for part in parts):
        raise ValueError("tags must be text")
    found = {" ".join(tag.split()).lower() for part in parts for tag in part.split(",")} - {""}
    if len(found) > MAX_TAGS:
        raise ValueError(f"an item can have {MAX_TAGS} tags at most")
    if any(len(tag) > MAX_TAG_LENGTH for tag in found):
        raise ValueError(f"a tag can have {MAX_TAG_LENGTH} characters at most")
    return sorted(found)


def normalize_item_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the supplied item fields only; return them normalized."""
    unknown = sorted(set(fields) - set(ITEM_FIELDS))
    if unknown:
        raise ValueError(f"unknown item field(s): {', '.join(unknown)}")
    out: dict[str, Any] = {}
    for field, value in fields.items():
        if field == "name":
            value = (_text(value, field) or "").strip()
            if not value:
                raise ValueError("name is required")
        elif field in ("purchase_date", "warranty_until", "kept_on"):
            value = parse_iso_date(value, field)
        elif field == "price":
            value = _amount(value, field)
        elif field == "quantity":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("quantity must be a whole number")
            if not 1 <= value <= MAX_QUANTITY:
                raise ValueError(f"quantity must be 1 to {MAX_QUANTITY}, got {value}")
        elif field == "remaining":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("remaining must be a whole number, 0 or more")
        elif field == "category":
            value = " ".join((_text(value, field) or "").split()).lower() or None
        elif field == "tags":
            value = ", ".join(split_tags(value)) or None
        elif field == "given_to":
            value = " ".join((_text(value, field) or "").split()) or None
        elif field == "notes":
            value = "\n".join((_text(value, field) or "").splitlines()).strip() or None
        elif field == "currency":
            value = _currency(value)
        elif field == "status":
            value = " ".join((_text(value, field) or "").split()).lower()
            if value not in VALID_STATUSES:
                raise ValueError(f"status must be one of {', '.join(VALID_STATUSES)}, got {value!r}")
        else:
            value = _text(value, field)
        out[field] = value
    return out


def normalize_invoice_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the supplied invoice fields only; return them normalized."""
    unknown = sorted(set(fields) - set(INVOICE_FIELDS))
    if unknown:
        raise ValueError(f"unknown invoice field(s): {', '.join(unknown)}")
    out: dict[str, Any] = {}
    for field, value in fields.items():
        if field == "date":
            value = parse_iso_date(value, "invoice date")
        elif field == "total":
            value = _amount(value, "invoice total")
        elif field == "currency":
            value = None if value is None else _currency(value)
        else:
            value = (_text(value, field) or "").strip() or None
        out[field] = value
    return out


def _keep_count(old: Mapping[str, Any], changes: dict[str, Any]) -> None:
    """Make status and pieces left agree after ``changes``, which it completes.

    Things that are gone have none left; using the last piece makes an item
    "used up"; getting some back makes it active again.
    """
    # A form sends every field: only what differs is a decision.
    counted = ("quantity", "remaining", "status", "given_to")
    new = {f: changes[f] for f in counted if f in changes and changes[f] != old[f]}
    quantity, status = changes.get("quantity", old["quantity"]), changes.get("status", old["status"])
    if new.get("given_to") and "status" not in new:
        new["status"] = status = "given away"
    if "remaining" in new:
        left = new["remaining"]
        if left > quantity:
            raise ValueError(f"remaining cannot be more than the {quantity} bought")
        if "status" not in new:
            status = "used up" if left == 0 else "active" if old["status"] in GONE else old["status"]
        elif (left == 0) != (status in GONE):
            raise ValueError(f"an item with {left} left cannot be {status}")
    elif status in GONE:
        left = 0
    elif old["status"] in GONE or old["remaining"] == old["quantity"]:
        left = quantity
    else:
        left = old["remaining"]
        if left > quantity:
            raise ValueError(f"quantity cannot be less than the {left} left")
    changes.update(status=status, remaining=left)
    if status != "given away":
        if new.get("given_to"):
            raise ValueError(f"an item that is {status} cannot be given to someone")
        changes["given_to"] = None


def insert_item(conn: sqlite3.Connection, fields: Mapping[str, Any]) -> int:
    """Validate and insert one item; return its id.

    Blank currency, status and quantity take their defaults, and the warranty defaults
    to a set number of months after purchase when only the purchase date is known.
    """
    values = dict(fields)
    values["name"] = values.get("name")
    values["currency"] = values.get("currency") or default_currency()
    values["status"] = values.get("status") or "active"
    values["quantity"] = 1 if values.get("quantity") is None else values["quantity"]
    given = values.pop("remaining", None)
    values = normalize_item_fields(values)
    blank = {"quantity": values["quantity"], "status": "active", "remaining": values["quantity"],
             "given_to": None}
    if given is not None:
        values.update(normalize_item_fields({"remaining": given}))
    _keep_count(blank, values)
    if values.get("warranty_until") is None and values.get("purchase_date") is not None:
        values["warranty_until"] = default_warranty(values["purchase_date"])
    values["created_at"] = values["updated_at"] = now_iso()
    cur = conn.execute(
        f"INSERT INTO items ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
        tuple(values.values()),
    )
    return int(cur.lastrowid)


def update_item(conn: sqlite3.Connection, item_id: int, changes: Mapping[str, Any]) -> bool:
    """Validate and store the given fields only; False if there is no such item."""
    values = normalize_item_fields(changes)
    old = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if old is None:
        return False
    if {"quantity", "remaining", "status", "given_to"} & set(values):
        _keep_count(old, values)
    values["updated_at"] = now_iso()
    cur = conn.execute(
        f"UPDATE items SET {', '.join(f'{f} = :{f}' for f in values)} WHERE id = :id",
        {**values, "id": item_id},
    )
    return cur.rowcount > 0


def with_comment(notes: str | None, comment: str | None, event: str = "") -> str | None:
    """The notes with one more dated line; unchanged if there is nothing to say.

    ``event`` is what happened to the item, such as "used 2".
    """
    text = " ".join((_text(comment, "comment") or "").split())
    if not text:
        return notes
    today = date.today()
    line = f"{today.day} {today:%b %Y}: " + (f"{event}, " if event else "") + text
    return f"{notes}\n{line}" if notes else line


def link_items(conn: sqlite3.Connection, invoice_id: int, item_ids: Iterable[int]) -> None:
    """Link items to an invoice and point ``invoices.item_id`` at the first one."""
    ids = list(item_ids)
    conn.executemany(
        "INSERT OR IGNORE INTO invoice_items (invoice_id, item_id) VALUES (?, ?)",
        [(invoice_id, item_id) for item_id in ids],
    )
    if ids:
        conn.execute(
            "UPDATE invoices SET item_id = COALESCE(item_id, ?) WHERE id = ?", (ids[0], invoice_id)
        )


def linked_item_ids(conn: sqlite3.Connection, invoice_id: int) -> list[int]:
    """Ids of all items linked to an invoice, through either link."""
    rows = conn.execute(
        """
        SELECT item_id FROM invoice_items WHERE invoice_id = :id
        UNION SELECT item_id FROM invoices WHERE id = :id AND item_id IS NOT NULL
        ORDER BY item_id
        """,
        {"id": invoice_id},
    )
    return [row["item_id"] for row in rows]


def alnum_key(value: str | None) -> str:
    """Casefolded letters and digits only, without diacritics."""
    decomposed = unicodedata.normalize("NFKD", value or "").casefold()
    return "".join(ch for ch in decomposed if ch.isalnum())


def vendor_key(vendor: str | None) -> str:
    """Vendor name for comparisons: no legal form, case, accents or punctuation."""
    return alnum_key(_LEGAL_SUFFIX.sub("", (vendor or "").strip().casefold()))


_LEGAL_FORM = re.compile(
    _LEGAL_SUFFIX.pattern + r"|[\s,]+(?:sp\.?\s*z\.?\s*o\.?\s*o|uc|s\.a)\.?\s*$",
    re.IGNORECASE,
)


def short_vendor(vendor: str) -> str:
    """A shop's name as people say it, without "s.r.o." and the like; for display."""
    return _LEGAL_FORM.sub("", vendor.strip()) or vendor


EMAIL_SUFFIX = ".txt"
"""An archived order email; everything else in the archive is a PDF."""


def paper(path: str | None) -> str | None:
    """What an archived document is, in one word for people."""
    return ("email" if path.endswith(EMAIL_SUFFIX) else "PDF") if path else None


def dedupe_key(vendor: str | None, invoice_no: str | None) -> str | None:
    """``sha256(vendor + invoice_no)`` over normalized values; None if either is missing."""
    vendor_part, number_part = vendor_key(vendor), alnum_key(invoice_no)
    if not vendor_part or not number_part:
        return None
    return hashlib.sha256(f"{vendor_part}\n{number_part}".encode()).hexdigest()


def set_dedupe_key_if_empty(conn: sqlite3.Connection, invoice_id: int, key: str | None) -> None:
    """Record the content key, but never replace one set at ingestion.

    Ingestion may key rows by mail message id to recognise mail it has already
    fetched; overwriting that would make the next scan fetch it again.
    """
    if key is not None:
        conn.execute(
            """
            UPDATE invoices SET dedupe_key = :key
            WHERE id = :id AND dedupe_key IS NULL
              AND NOT EXISTS (SELECT 1 FROM invoices WHERE dedupe_key = :key)
            """,
            {"key": key, "id": invoice_id},
        )


def find_invoice(
    conn: sqlite3.Connection, vendor: str | None, invoice_no: str | None
) -> sqlite3.Row | None:
    """Oldest invoice with the same normalized vendor and number."""
    key = dedupe_key(vendor, invoice_no)
    if key is None:
        return None
    rows = conn.execute(
        "SELECT * FROM invoices WHERE vendor IS NOT NULL AND invoice_no IS NOT NULL ORDER BY id"
    )
    return next((r for r in rows if dedupe_key(r["vendor"], r["invoice_no"]) == key), None)
