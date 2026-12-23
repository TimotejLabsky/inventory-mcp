"""The approval queue: one ``pending`` row per invoice that needs a human.

``payload_json`` of every row written here::

    {"invoice_id": 7,
     "invoice": {"vendor", "invoice_no", "date", "total", "currency"},
     "items": [{"name", "price", "brand", ..., "warranty_months"}],
     "possible_duplicate_of": {...}}          # only for suspected duplicates

Items inherit vendor, date and currency from the invoice unless they carry
their own, so correcting the invoice date corrects every item.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

from inventory_mcp import returns, store
from inventory_mcp.models import add_months, parse_iso_date

PENDING_STATUSES: tuple[str, ...] = ("open", "approved", "rejected", "edited")
ACTIONS: tuple[str, ...] = ("approve", "reject", "edit")
RETURN = "return"
"""Kind of entry for a credit note; its payload has ``returned`` lines and no items.

A cancelled order is one too; ``cancelled_items`` are the ids of what it brought."""


def add_pending(
    conn: sqlite3.Connection,
    kind: str,
    payload: Mapping[str, Any],
    reason: str,
    confidence: float | None,
) -> int:
    """Queue one entry; the payload must name its invoice."""
    if "invoice_id" not in payload:
        raise ValueError("pending payload must contain invoice_id")
    cur = conn.execute(
        """
        INSERT INTO pending (kind, payload_json, reason, confidence, status, created_at)
        VALUES (?, ?, ?, ?, 'open', ?)
        """,
        (kind, json.dumps(payload, ensure_ascii=False), reason, confidence, store.now_iso()),
    )
    return int(cur.lastrowid)


def find_pending(
    conn: sqlite3.Connection, invoice_id: int, *, open_only: bool = False
) -> sqlite3.Row | None:
    """A pending entry for the invoice, if there is one."""
    return conn.execute(
        f"""
        SELECT * FROM pending
        WHERE CASE WHEN json_valid(payload_json)
                   THEN json_extract(payload_json, '$.invoice_id') END = ?
          {"AND status = 'open'" if open_only else ""}
        ORDER BY id LIMIT 1
        """,
        (invoice_id,),
    ).fetchone()


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """A pending row with its payload parsed (raw text if it is not JSON)."""
    entry = dict(row)
    raw = entry.pop("payload_json")
    try:
        entry["payload"] = json.loads(raw)
    except (TypeError, ValueError):
        entry["payload"] = raw
    return entry


def groups(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Open entries with what may be the same purchase, to be decided together.

    Each group has an ``id`` (its lowest entry id) and its ``documents``: what is
    on file already first, then the entries, which carry a ``pending_id``. Two
    copies of a third document are in one group.
    """
    rows = conn.execute("SELECT * FROM pending WHERE status = 'open' ORDER BY id").fetchall()
    entries = [row_to_dict(row) for row in rows]
    waiting = {
        entry["payload"]["invoice_id"]: entry for entry in entries
        if isinstance(entry["payload"], dict) and entry["payload"].get("invoice_id")
    }
    found: list[set[tuple[str, int]]] = []
    for invoice_id, entry in waiting.items():
        other = _original(conn, entry["payload"].get("possible_duplicate_of"), set(waiting))
        if other is None or other == ("invoice", invoice_id):
            continue
        joined = {("invoice", invoice_id), other}
        for group in [group for group in found if group & joined]:
            found.remove(group)
            joined |= group
        found.append(joined)
    result = []
    for group in found:
        documents = [
            _waiting_document(conn, waiting[key]) if kind == "invoice" and key in waiting
            else _filed_document(conn, kind, key)
            for kind, key in sorted(group)
        ]
        documents.sort(key=lambda document: document["pending_id"] or 0)
        ids = [document["pending_id"] for document in documents if document["pending_id"]]
        result.append({"id": ids[0], "pending_ids": ids, "documents": documents})
    return sorted(result, key=lambda group: group["id"])


def _original(
    conn: sqlite3.Connection, reference: Any, waiting: set[int]
) -> tuple[str, int] | None:
    """The document a reference points at; a filed copy leads on to its original."""
    if not isinstance(reference, dict):
        return None
    if item_id := reference.get("item_id"):
        row = conn.execute("SELECT id FROM items WHERE id = ?", (item_id,)).fetchone()
        return ("item", row["id"]) if row else None
    seen: set[int] = set()
    invoice_id = reference.get("invoice_id")
    while invoice_id not in seen:
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if row is None:
            return None
        seen.add(invoice_id)
        if invoice_id not in waiting and not store.linked_item_ids(conn, invoice_id):
            next_id = (_record(row).get("duplicate_of") or {}).get("invoice_id")
            if _record(row).get("outcome") == "duplicate" and next_id:
                invoice_id = next_id
    return "invoice", invoice_id


def _record(invoice: sqlite3.Row) -> dict[str, Any]:
    """What ingestion stored about an invoice; empty if there is nothing usable."""
    try:
        record = json.loads(invoice["extracted_json"])
    except (TypeError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _document(**fields: Any) -> dict[str, Any]:
    names = ("pending_id", "invoice_id", "kind", "vendor", "invoice_no", "date", "total",
             "currency", "items", "document", "state", "reason")
    return {name: fields.get(name) for name in names}


def _waiting_document(conn: sqlite3.Connection, entry: dict[str, Any]) -> dict[str, Any]:
    payload = entry["payload"]
    row = conn.execute("SELECT * FROM invoices WHERE id = ?", (payload["invoice_id"],)).fetchone()
    invoice = payload.get("invoice") or {}
    reasons = (entry["reason"] or "").split("; ")
    return _document(
        **{key: invoice.get(key) for key in ("vendor", "invoice_no", "date", "total", "currency")},
        pending_id=entry["id"], invoice_id=payload["invoice_id"], state="waiting",
        kind=((_record(row).get("extraction") or {}).get("document_type") if row else None),
        document=store.paper(row["pdf_path"] if row else None),
        reason="; ".join(part for part in reasons if part != "possible duplicate") or None,
        items=[{"id": None, **{key: item.get(key) for key in ("name", "quantity", "price")}}
               for item in payload.get("items") or [] if isinstance(item, dict)],
    )


def _filed_document(conn: sqlite3.Connection, kind: str, key: int) -> dict[str, Any]:
    if kind == "item":
        row = conn.execute("SELECT * FROM items WHERE id = ?", (key,)).fetchone()
        ids, fields = [key], {"vendor": row["vendor"], "date": row["purchase_date"],
                              "total": row["price"], "currency": row["currency"]}
    else:
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (key,)).fetchone()
        ids = store.linked_item_ids(conn, key)
        fields = {name: row[name] for name in ("vendor", "invoice_no", "date", "total", "currency")}
        fields.update(invoice_id=key, document=store.paper(row["pdf_path"]),
                      kind=(_record(row).get("extraction") or {}).get("document_type"))
    items = [
        dict(conn.execute("SELECT id, name, quantity, price FROM items WHERE id = ?", (i,)).fetchone())
        for i in ids
    ]
    return _document(**fields, items=items, state="in the inventory" if ids else "not added")


def return_candidates(conn: sqlite3.Connection, payload: Any) -> list[dict[str, Any]]:
    """What the user has that a return may be about."""
    if not isinstance(payload, dict):
        return []
    if ids := payload.get("cancelled_items"):
        return returns.chosen(conn, ids)
    return returns.candidates(conn, payload.get("invoice") or {}, payload.get("returned") or [])


def resolve_return(conn: sqlite3.Connection, pending_id: int, item_ids: list[int]) -> dict[str, Any]:
    """Mark the items as returned and close the entry; all or nothing."""
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute("SELECT * FROM pending WHERE id = ?", (pending_id,)).fetchone()
    if row is None:
        raise ValueError(f"pending entry {pending_id} not found")
    if row["status"] != "open" or row["kind"] != RETURN:
        raise ValueError(f"pending entry {pending_id} is not a return that waits")
    if not item_ids:
        raise ValueError("choose what was returned, or reject the entry")
    payload = json.loads(row["payload_json"])
    for item_id in dict.fromkeys(item_ids):
        item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if item is None:
            raise ValueError(f"item {item_id} not found")
        count = returns.pieces(payload.get("returned") or [], dict(item))
        returns.take_back(conn, item_id, count, (payload.get("invoice") or {}).get("invoice_no"),
                          cancelled=bool(payload.get("cancelled_items")))
    conn.execute("UPDATE pending SET status = 'approved', resolved_at = ? WHERE id = ?",
                 (store.now_iso(), pending_id))
    invoice = conn.execute("SELECT * FROM invoices WHERE id = ?", (payload["invoice_id"],)).fetchone()
    if invoice:
        record = {**_record(invoice), "outcome": "returned"}
        conn.execute("UPDATE invoices SET extracted_json = ? WHERE id = ?",
                     (json.dumps(record, ensure_ascii=False), invoice["id"]))
    items = [dict(conn.execute("SELECT * FROM items WHERE id = ?", (i,)).fetchone())
             for i in dict.fromkeys(item_ids)]
    return {"items": items}


def resolve_group(
    conn: sqlite3.Connection, add: list[int], same: list[int]
) -> dict[str, Any]:
    """Decide entries of one group: ``add`` are purchases, ``same`` only repeat one.

    All or nothing. Raises ``ValueError`` if the entries are not of one group, or
    if nothing would be left of the purchase that ``same`` repeats.
    """
    chosen = [*add, *same]
    if not chosen or len(set(chosen)) != len(chosen):
        raise ValueError("give each entry once, either to add or as the same purchase")
    conn.execute("BEGIN IMMEDIATE")
    group = next((g for g in groups(conn) if chosen[0] in g["pending_ids"]), None)
    if group is None or not set(chosen) <= set(group["pending_ids"]):
        raise ValueError("these entries are not possible duplicates of each other")
    kept = next((d for d in group["documents"] if d["state"] == "in the inventory"), None)
    kept = kept or next((d for d in group["documents"] if d["pending_id"] in add), None)
    if same and kept is None:
        raise ValueError("one of them has to be added; if you want none, reject them")
    items = [item for pending_id in add for item in _resolve(conn, pending_id, "approve")["items"]]
    for document in group["documents"]:
        if document["pending_id"] not in same:
            continue
        _resolve(conn, document["pending_id"], "reject")
        row = conn.execute(
            "SELECT extracted_json FROM invoices WHERE id = ?", (document["invoice_id"],)
        ).fetchone()
        if row and kept["invoice_id"]:  # shown as "already on file", not as rejected
            record = {**_record(row), "outcome": "duplicate",
                      "duplicate_of": {"invoice_id": kept["invoice_id"]}}
            conn.execute("UPDATE invoices SET extracted_json = ? WHERE id = ?",
                         (json.dumps(record, ensure_ascii=False), document["invoice_id"]))
    return {"items": items, "same_purchase": same}


def apply_payload(
    conn: sqlite3.Connection, payload: Mapping[str, Any]
) -> tuple[list[int], dict[str, Any]]:
    """Create the payload's items and link them to its invoice.

    Returns the new item ids and the normalized payload. Raises ``ValueError``
    when something is missing or invalid; the caller must then roll back.
    """
    invoice_id = payload.get("invoice_id")
    if conn.execute("SELECT 1 FROM invoices WHERE id = ?", (invoice_id,)).fetchone() is None:
        raise ValueError(f"invoice {invoice_id} not found")
    if store.linked_item_ids(conn, invoice_id):
        raise ValueError(f"invoice {invoice_id} already has items")

    invoice = payload.get("invoice") or {}
    items = payload.get("items")
    if not isinstance(invoice, Mapping):
        raise ValueError("invoice must be an object")
    if not items:
        raise ValueError("there are no items to add; supply them in edits.items or reject")
    if not isinstance(items, list) or not all(isinstance(item, Mapping) for item in items):
        raise ValueError("items must be a list of objects")
    invoice = store.normalize_invoice_fields(invoice)

    item_ids = []
    for item in items:
        fields = {
            "vendor": invoice.get("vendor"),
            "purchase_date": invoice.get("date"),
            "currency": invoice.get("currency"),
        }
        fields.update({key: value for key, value in item.items() if value is not None})
        if fields.get("price") is not None and not fields["currency"]:
            raise ValueError("currency is unknown; supply it in edits.invoice.currency")
        months = fields.pop("warranty_months", None)
        if months is not None:
            if isinstance(months, bool) or not isinstance(months, int) or not 1 <= months <= 1200:
                raise ValueError("warranty_months must be a whole number from 1 to 1200")
            purchased = parse_iso_date(fields["purchase_date"], "purchase_date")
            if purchased and not fields.get("warranty_until"):
                fields["warranty_until"] = add_months(purchased, months)
        item_ids.append(store.insert_item(conn, fields))

    if invoice:
        conn.execute(
            f"UPDATE invoices SET {', '.join(f'{k} = ?' for k in invoice)} WHERE id = ?",
            (*invoice.values(), invoice_id),
        )
        store.set_dedupe_key_if_empty(
            conn, invoice_id, store.dedupe_key(invoice.get("vendor"), invoice.get("invoice_no"))
        )
    store.link_items(conn, invoice_id, item_ids)
    return item_ids, {**payload, "invoice": invoice}


def _merge_edits(payload: dict[str, Any], edits: Mapping[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(edits) - {"invoice", "items"})
    if unknown:
        raise ValueError(f"edits may only contain 'invoice' and 'items', got: {', '.join(unknown)}")
    merged = dict(payload)
    if "invoice" in edits:
        if not isinstance(edits["invoice"], Mapping):
            raise ValueError("edits.invoice must be an object")
        merged["invoice"] = {**(payload.get("invoice") or {}), **edits["invoice"]}
    if "items" in edits:
        merged["items"] = edits["items"]
    return merged


def resolve(
    conn: sqlite3.Connection, pending_id: int, action: str, edits: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Resolve one open entry inside a single write transaction.

    Raises ``ValueError`` without changing anything if the entry is missing,
    already resolved, or cannot be applied.
    """
    # Take the write lock before reading, so a second resolver sees our result.
    conn.execute("BEGIN IMMEDIATE")
    return _resolve(conn, pending_id, action, edits)


def _resolve(
    conn: sqlite3.Connection, pending_id: int, action: str, edits: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    action = (action or "").strip().lower()
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}, got {action!r}")
    if action == "edit" and not edits:
        raise ValueError("action 'edit' needs edits")
    if action == "reject" and edits:
        raise ValueError("edits cannot be combined with 'reject'")

    row = conn.execute("SELECT * FROM pending WHERE id = ?", (pending_id,)).fetchone()
    if row is None:
        raise ValueError(f"pending entry {pending_id} not found")
    if row["status"] != "open":
        raise ValueError(f"pending entry {pending_id} is already resolved ({row['status']})")

    if row["kind"] == RETURN and action != "reject":
        raise ValueError(
            f"pending entry {pending_id} is a return: say which items were sent back, or reject it"
        )

    item_ids: list[int] = []
    payload_json = row["payload_json"]
    if action == "reject":
        status = "rejected"
    else:
        status = "edited" if edits else "approved"
        try:
            payload = json.loads(payload_json)
        except (TypeError, ValueError):
            payload = None
        if not isinstance(payload, dict):
            raise ValueError(f"pending entry {pending_id} has an unreadable payload; reject it")
        item_ids, payload = apply_payload(conn, _merge_edits(payload, edits or {}))
        payload_json = json.dumps(payload, ensure_ascii=False)
    conn.execute(
        "UPDATE pending SET status = ?, payload_json = ?, resolved_at = ? WHERE id = ?",
        (status, payload_json, store.now_iso(), pending_id),
    )
    row = conn.execute("SELECT * FROM pending WHERE id = ?", (pending_id,)).fetchone()
    items = [
        dict(conn.execute("SELECT * FROM items WHERE id = ?", (i,)).fetchone()) for i in item_ids
    ]
    return {"pending": row_to_dict(row), "items": items}
