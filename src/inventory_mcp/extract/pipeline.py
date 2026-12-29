"""Archived invoice PDF or order email → items, or an entry in the approval queue.

Entry point for ingestion: :func:`process_invoice`.
"""

from __future__ import annotations

import io
import json
import logging
import re
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import pdfplumber
import pypdfium2 as pdfium

from inventory_mcp import approvals, categories, db, returns, store
from inventory_mcp.config import owner_names
from inventory_mcp.extract.llm import LLMClient, LLMUnavailable
from inventory_mcp.extract.schema import Assessment, Extraction, InvalidOutput, assess
from inventory_mcp.models import FOOD
from inventory_mcp.store import EMAIL_SUFFIX

logger = logging.getLogger(__name__)

INSERTED = "inserted"
PENDING = "pending"
DUPLICATE = "duplicate"
NOTHING = "nothing"
RETURNED = "returned"
FAILED = "failed"

MAX_TEXT_CHARS = 40_000
MAX_IMAGE_PAGES = 5
MAX_IMAGE_SIDE = 2000  # pixels
MIN_TEXT_CHARS = 40
"""Fewer letters and digits than this counts as "no text layer"."""

DUPLICATE_DAYS = 7
DUPLICATE_AMOUNT = 0.05
SAME_PURCHASE_DAYS = 30
"""Most days between an order or delivery and its invoice."""
ELSEWHERE_DAYS = 60
"""Most days between two orders of one thing, when the first shop did not deliver."""

MIN_SERIAL = 6
"""Shorter ones, such as "1" or "A12", are not unique."""

_CID = re.compile(r"\(cid:\d+\)")
_pdfium_lock = threading.Lock()  # PDFium is not thread-safe


class UnreadablePdf(ValueError):
    """The file is not a PDF we can open (corrupt, encrypted, empty)."""


@dataclass
class Document:
    """Model input made from a PDF or an email: either text or page images."""

    text: str | None
    images: list[bytes]
    truncated: bool
    email: bool = False


def read_document(path: Path) -> Document:
    """An archived PDF, or the text of an order email."""
    data = path.read_bytes()
    if path.suffix != EMAIL_SUFFIX:
        return read_pdf(data)
    text = data.decode("utf-8", errors="replace")
    return Document(text[:MAX_TEXT_CHARS], [], len(text) > MAX_TEXT_CHARS, email=True)


def read_pdf(data: bytes) -> Document:
    """Use the text layer if there is one, otherwise render the pages."""
    try:
        text = _read_text(data)
        unmapped = len(_CID.findall(text))
        readable = sum(ch.isalnum() for ch in _CID.sub("", text))
        # Many (cid:N) means the font has no character map: read it as a scan.
        if readable >= MIN_TEXT_CHARS and unmapped * 10 < readable:
            return Document(text[:MAX_TEXT_CHARS], [], len(text) > MAX_TEXT_CHARS)
        images, page_count = _render_pages(data)
    except Exception as exc:  # the parsers raise many unrelated types on bad input
        raise UnreadablePdf(type(exc).__name__) from exc
    if not images:
        raise UnreadablePdf("no pages")
    return Document(None, images, page_count > len(images))


def _read_text(data: bytes) -> str:
    parts: list[str] = []
    length = 0
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            parts.append(page.extract_text() or "")
            page.close()
            length += len(parts[-1])
            if length > MAX_TEXT_CHARS:
                break
    return "\n\n".join(parts)


def _render_pages(data: bytes) -> tuple[list[bytes], int]:
    images = []
    with _pdfium_lock:
        pdf = pdfium.PdfDocument(data)
        try:
            page_count = len(pdf)
            for index in range(min(page_count, MAX_IMAGE_PAGES)):
                page = pdf[index]
                scale = min(200 / 72, MAX_IMAGE_SIDE / max(*page.get_size(), 1))
                buffer = io.BytesIO()
                page.render(scale=scale).to_pil().convert("RGB").save(buffer, format="PNG")
                images.append(buffer.getvalue())
                page.close()
        finally:
            pdf.close()
    return images, page_count


def extract_document(
    path: Path, client: LLMClient, categories: Mapping[str, str | None] | None = None
) -> tuple[Extraction, Assessment]:
    """Run an archived file through the model and the checks; no database involved.

    Raises :class:`UnreadablePdf`, ``InvalidOutput`` or ``LLMUnavailable``.
    """
    document = read_document(path)
    extraction = client.extract(
        text=document.text, images=document.images, categories=categories,
        **({"email": True} if document.email else {}),
    )
    return extraction, _assess(extraction, document)


def _assess(extraction: Extraction, document: Document) -> Assessment:
    return assess(
        extraction, source_text=document.text, truncated=document.truncated, email=document.email,
        owners=owner_names(),
    )


def process_invoice(invoice_id: int, *, client: LLMClient | None = None) -> str:
    """Extract one archived invoice and file the result.

    Call it after committing an ``invoices`` row with ``pdf_path`` set. Returns:

    - ``"inserted"``: items were created and linked.
    - ``"pending"``: queued for a human.
    - ``"duplicate"``: an invoice already on file; nothing added.
    - ``"nothing"``: services, food, payment slips or no invoice; kept on file, nothing to add.
    - ``"returned"``: a credit note; what was sent back is marked as returned.
    - ``"failed"``: nothing written and ``extracted_json`` is still NULL, so a
      later call tries again (LLM outage, missing file, unknown invoice).

    Calling it again for a processed invoice returns the earlier outcome without
    contacting the model. Database errors propagate.
    """
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if row is None:
            logger.error("invoice %s does not exist", invoice_id)
            return FAILED
        if (outcome := _previous_outcome(conn, row)) is not None:
            return outcome
        known = categories.described(conn)
    if not row["pdf_path"]:
        logger.error("invoice %s has no pdf_path", invoice_id)
        return FAILED

    # No connection is open here: the model can take minutes.
    extraction: Extraction | None = None
    checked = Assessment(invoice={}, items=[], confidence=0.0)
    try:
        extraction, checked = extract_document(
            Path(row["pdf_path"]), client or LLMClient(), known
        )
    except OSError as exc:
        logger.error("invoice %s: cannot read the file: %s", invoice_id, type(exc).__name__)
        return FAILED
    except LLMUnavailable as exc:
        logger.warning("invoice %s: extraction model unavailable: %s", invoice_id, exc)
        return FAILED
    except UnreadablePdf as exc:
        checked.issues.append(f"PDF is unreadable ({exc})")
    except InvalidOutput:
        checked.issues.append("the model returned no valid result")

    with db.connection() as conn:
        # Serialize the duplicate check and the write against other writers.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if row is None:
            return FAILED
        if (outcome := _previous_outcome(conn, row)) is not None:
            return outcome
        outcome = _file_result(conn, invoice_id, extraction, checked)
    logger.info("invoice %s: %s (confidence %.2f)", invoice_id, outcome, checked.confidence)
    return outcome


def _previous_outcome(conn: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    """Outcome of an earlier run, or None if the invoice still needs one."""
    if store.linked_item_ids(conn, row["id"]):
        return INSERTED
    if approvals.find_pending(conn, row["id"]) is not None:
        return PENDING
    if row["extracted_json"] is None:
        return None
    try:
        outcome = json.loads(row["extracted_json"])["outcome"]
        return outcome if outcome in (DUPLICATE, NOTHING, RETURNED) else PENDING
    except (ValueError, LookupError, TypeError):
        return PENDING


def settle_pending() -> dict[str, int]:
    """Check open entries again, without the model, and file those now clear.

    An order confirmation is settled once its invoice has arrived, and improved
    rules also reach what was read earlier. Entries still unclear stay as they are.
    """
    with db.connection() as conn:
        entries = conn.execute(
            "SELECT id, payload_json FROM pending WHERE status = 'open' ORDER BY id"
        ).fetchall()
    counts: dict[str, int] = {}
    for entry in entries:
        try:
            outcome = _settle(entry["id"], json.loads(entry["payload_json"])["invoice_id"])
        except Exception:  # one odd entry must not keep the others waiting
            logger.exception("pending entry %s could not be checked again", entry["id"])
            continue
        if outcome:
            counts[outcome] = counts.get(outcome, 0) + 1
    if counts:
        logger.info("settled entries that waited for approval: %s", counts)
    return counts


def _settle(pending_id: int, invoice_id: int) -> str | None:
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        known = {*categories.described(conn), FOOD}
    if row is None or not row["extracted_json"] or not row["pdf_path"]:
        return None
    stored = json.loads(row["extracted_json"]).get("extraction")
    if not stored:
        return None
    extraction = Extraction.model_validate(stored)
    for line in extraction.items:
        if line.category not in known:  # renamed or removed since
            line.category = None
    if extraction.document_type == "other" and not extraction.items:
        document = Document(None, [], True)  # long terms: slow to read, nothing to compare
    else:
        document = read_document(Path(row["pdf_path"]))
    checked = _assess(extraction, document)
    with db.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        entry = conn.execute("SELECT status, kind FROM pending WHERE id = ?", (pending_id,)).fetchone()
        if entry is None or entry["status"] != "open" or store.linked_item_ids(conn, invoice_id):
            return None  # the user was faster
        old_return = extraction.document_type == "credit_note" and entry["kind"] != approvals.RETURN
        if _decide(conn, invoice_id, extraction, checked)[0] == PENDING and not old_return:
            return None
        conn.execute("DELETE FROM pending WHERE id = ?", (pending_id,))
        outcome = _file_result(conn, invoice_id, extraction, checked)
    logger.info("invoice %s: %s after checking again", invoice_id, outcome)
    return outcome


def _decide(
    conn: sqlite3.Connection, invoice_id: int, extraction: Extraction | None, checked: Assessment
) -> tuple[str, list[str], dict[str, Any] | None]:
    """``(outcome, reasons to ask, what it duplicates)``."""
    kind = extraction.document_type if extraction else None
    reasons = list(checked.issues)
    if kind == "credit_note":
        if copy := _same_credit_note(conn, invoice_id, checked):
            return DUPLICATE, reasons, copy
        if checked.nothing_to_add:
            return NOTHING, reasons, None
        if returns.find(conn, checked.invoice, checked.returned, checked.source_text):
            return RETURNED, reasons, None
        return PENDING, ["something was returned; choose what it was"], None
    if twin := _order_and_invoice(conn, invoice_id, extraction, checked):
        return DUPLICATE, reasons, {"invoice_id": twin}
    duplicate_of, certain = _find_duplicate(conn, invoice_id, checked, kind)
    if certain:
        return DUPLICATE, reasons, duplicate_of
    if checked.nothing_to_add:
        return NOTHING, reasons, duplicate_of
    if owned := _same_serial(conn, invoice_id, checked):
        duplicate_of = owned
        reasons.insert(0, "same serial number as something on file")
    elif not duplicate_of and (twin := _elsewhere(conn, invoice_id, checked)):
        duplicate_of = twin
        reasons.insert(0, "the same thing from another shop, maybe ordered again")
    if duplicate_of:
        reasons.insert(0, "possible duplicate")
    if not reasons and not checked.auto_insert:
        reasons.append("low confidence")
    return (PENDING if reasons else INSERTED), reasons, duplicate_of


def _file_result(
    conn: sqlite3.Connection, invoice_id: int, extraction: Extraction | None, checked: Assessment
) -> str:
    payload: dict[str, Any] = {
        "invoice_id": invoice_id, "invoice": checked.invoice, "items": checked.items,
    }
    outcome, reasons, duplicate_of = _decide(conn, invoice_id, extraction, checked)
    if duplicate_of:
        payload["possible_duplicate_of"] = duplicate_of

    record = {
        "outcome": outcome,
        "extraction": extraction.model_dump() if extraction else None,
        "issues": reasons,
        "duplicate_of": duplicate_of,
    }
    # COALESCE keeps what ingestion already knew when the model found nothing.
    conn.execute(
        """
        UPDATE invoices SET
            vendor = COALESCE(:vendor, vendor), invoice_no = COALESCE(:invoice_no, invoice_no),
            date = COALESCE(:date, date), total = COALESCE(:total, total),
            currency = COALESCE(:currency, currency),
            extracted_json = :record, confidence = :confidence
        WHERE id = :id
        """,
        {
            **dict.fromkeys(store.INVOICE_FIELDS),
            **checked.invoice,
            "record": json.dumps(record, ensure_ascii=False),
            "confidence": checked.confidence,
            "id": invoice_id,
        },
    )
    if outcome == RETURNED:
        for item_id, count in returns.find(
            conn, checked.invoice, checked.returned, checked.source_text
        ) or []:
            returns.take_back(conn, item_id, count, checked.invoice["invoice_no"])
    elif outcome == INSERTED:
        approvals.apply_payload(conn, payload)
    elif outcome == DUPLICATE and _is_email(conn, duplicate_of.get("invoice_id")) \
            and not _is_email(conn, invoice_id):
        # The real invoice of an order approved from its email: show it with the items.
        conn.executemany(
            "INSERT OR IGNORE INTO invoice_items (invoice_id, item_id) VALUES (?, ?)",
            [(invoice_id, i) for i in store.linked_item_ids(conn, duplicate_of["invoice_id"])],
        )
    elif outcome == PENDING:
        kind = "new_item" if checked.items else "invoice_unmatched"
        if extraction and extraction.document_type == "credit_note":
            kind, payload["items"], payload["returned"] = approvals.RETURN, [], checked.returned
        approvals.add_pending(conn, kind, payload, "; ".join(reasons), checked.confidence)
    return outcome


def _delivered(conn: sqlite3.Connection, invoice_id: int, checked: Assessment) -> int | None:
    """The invoice whose items are all those on this delivery note without prices."""
    note, vendor = checked.invoice, store.vendor_key(checked.invoice.get("vendor"))
    if not vendor or note["total"] or not checked.items:
        return None
    if any(item["price"] is not None for item in checked.items):
        return None
    bought: dict[int, list[set[str]]] = {}
    for row in conn.execute(
        "SELECT v.id, v.vendor, v.date, i.name, i.model FROM invoices AS v "
        "JOIN invoice_items AS l ON l.invoice_id = v.id JOIN items AS i ON i.id = l.item_id "
        "WHERE v.id != ? ORDER BY v.id", (invoice_id,)
    ):
        days = _days_apart(note["date"], row["date"])
        if store.vendor_key(row["vendor"]) == vendor and days is not None and days <= SAME_PURCHASE_DAYS:
            bought.setdefault(row["id"], []).append(returns.item_keys(row["name"], row["model"]))
    for other, items in bought.items():
        if all(
            any(returns.item_keys(item["name"], item["model"]) & keys for keys in items)
            for item in checked.items
        ):
            return other
    return None


def _serials(text: str | None) -> set[str]:
    """The numbers in a serial field; two pieces may share one, as "A1, A2"."""
    keys = {store.alnum_key(part) for part in re.split(r"[,;\n]", text or "")}
    return {key for key in keys if len(key) >= MIN_SERIAL}


def _same_serial(
    conn: sqlite3.Connection, invoice_id: int, checked: Assessment
) -> dict[str, Any] | None:
    """What brought an item with one of these serial numbers, from whatever shop.

    A car that was resold has two invoices with different shops and prices.
    """
    serials = {serial for item in checked.items for serial in _serials(item["serial"])}
    if not serials:
        return None
    for item in conn.execute(
        "SELECT id, serial FROM items WHERE serial IS NOT NULL "
        "ORDER BY status NOT IN ('active', 'broken'), id"
    ):
        if _serials(item["serial"]) & serials:
            invoice = conn.execute(
                "SELECT invoice_id FROM invoice_items WHERE item_id = ? AND invoice_id != ? "
                "ORDER BY invoice_id LIMIT 1", (item["id"], invoice_id)
            ).fetchone()
            return {"invoice_id": invoice["invoice_id"]} if invoice else {"item_id": item["id"]}
    return None


def _product_keys(item: Any) -> set[str]:
    """What identifies a product in any shop: its full name, or its brand and model."""
    keys = {key for key in (store.alnum_key(item["name"]),) if len(key) >= 12}
    brand, model = store.alnum_key(item["brand"]), store.alnum_key(item["model"])
    if brand and len(model) >= 4 and any(ch.isdigit() for ch in model):
        keys.add(f"{brand} {model}")
    return keys


def _elsewhere(conn: sqlite3.Connection, invoice_id: int, checked: Assessment) -> dict[str, Any] | None:
    """Another shop's document with one of these things, bought at about the same time.

    An invoice is only compared with invoices: it may name the company behind
    the shop of a waiting order.
    """
    new, email = checked.invoice, _is_email(conn, invoice_id)
    wanted = set().union(*map(_product_keys, checked.items))
    shop = store.vendor_key(new.get("vendor"))
    if not wanted or not shop:
        return None
    bought = [(row["invoice_id"], row) for row in conn.execute(
        "SELECT l.invoice_id, i.name, i.brand, i.model FROM items AS i "
        "JOIN invoice_items AS l ON l.item_id = i.id WHERE i.status != 'returned' ORDER BY i.id"
    )]
    for row in conn.execute("SELECT payload_json FROM pending WHERE status = 'open' ORDER BY id"):
        payload = json.loads(row["payload_json"])
        bought += [(payload["invoice_id"], {"brand": None, "model": None, **item})
                   for item in payload.get("items") or []]
    for other_id, item in bought:
        if other_id == invoice_id or not wanted & _product_keys(item):
            continue
        other = conn.execute("SELECT * FROM invoices WHERE id = ?", (other_id,)).fetchone()
        if other is None or not email and _is_email(conn, other_id):
            continue
        days = _days_apart(new["date"], other["date"])
        if days is not None and days <= ELSEWHERE_DAYS and store.vendor_key(other["vendor"]) not in ("", shop):
            return {"invoice_id": other_id}
    return None


def _same_shop(a: str | None, b: str | None, *, loosely: bool) -> bool:
    """``loosely``: two words in common, such as a brand next to the owner's name."""
    if store.vendor_key(a) == store.vendor_key(b):
        return True
    words = [{store.alnum_key(word) for word in (name or "").split()} for name in (a, b)]
    return loosely and sum(len(word) >= 3 for word in words[0] & words[1]) >= 2


def _same_goods(conn: sqlite3.Connection, invoice_id: int, checked: Assessment, kind: str | None) -> int | None:
    """The invoice that already brought these goods, if this document charges nothing more.

    That is an order whose total is the same, even if the shop is spelled
    differently, or an invoice from the same shop with nothing left to pay.
    """
    new = checked.invoice
    cost = new["total"] if kind == "order_confirmation" else checked.cost
    if not cost or not checked.items:
        return None
    for other in conn.execute("SELECT * FROM invoices WHERE id != ? ORDER BY id", (invoice_id,)):
        days = _days_apart(new["date"], other["date"])
        if _two_orders(conn, invoice_id, new, other):
            continue
        if (
            days is None or days > SAME_PURCHASE_DAYS or not _close(cost, other["total"])
            or not _compatible(new["currency"], other["currency"])
            or not _same_shop(new["vendor"], other["vendor"], loosely=kind == "order_confirmation")
        ):
            continue
        items = conn.execute(
            "SELECT i.name, i.model FROM items AS i JOIN invoice_items AS l ON l.item_id = i.id "
            "WHERE l.invoice_id = ?", (other["id"],)
        ).fetchall()
        keys = [returns.item_keys(item["name"], item["model"]) for item in items]
        if all(
            any(returns.item_keys(item["name"], item["model"]) & known for known in keys)
            for item in checked.items
        ):
            return other["id"]
    return None


def _is_email(conn: sqlite3.Connection, invoice_id: int | None) -> bool:
    row = conn.execute("SELECT pdf_path FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    return bool(row) and store.paper(row["pdf_path"]) == "email"


def _two_orders(
    conn: sqlite3.Connection, invoice_id: int, new: dict[str, Any], other: sqlite3.Row
) -> bool:
    """Two order emails with different numbers: the same thing may be bought twice."""
    a, b = store.alnum_key(new["invoice_no"]), store.alnum_key(other["invoice_no"])
    return bool(a and b) and a != b and _is_email(conn, invoice_id) and _is_email(conn, other["id"])


def _copies(rows: list[sqlite3.Row], invoice_id: int) -> set[int]:
    """Documents settled as a duplicate of this one, directly or through another."""
    points_to: dict[int, int] = {}
    for row in rows:
        try:
            record = json.loads(row["extracted_json"])
            if record["outcome"] == DUPLICATE:
                points_to[row["id"]] = record["duplicate_of"]["invoice_id"]
        except (ValueError, LookupError, TypeError):
            continue
    copies: set[int] = set()
    while found := {a for a, b in points_to.items() if b in {invoice_id, *copies}} - copies:
        copies |= found
    return copies


def _words(names: list[str]) -> set[str]:
    keys = {store.alnum_key(word) for name in names for word in name.split()}
    return {key for key in keys if len(key) >= 4}


def _order_and_invoice(
    conn: sqlite3.Connection, invoice_id: int, extraction: Extraction | None, checked: Assessment
) -> int | None:
    """The settled invoice for this order email, or the approved order for this invoice.

    An email names the shop, an invoice the company behind it, so the shop may
    differ. The total must be equal, and the number, the goods or the shop agree.
    Each invoice settles one order: the same goods may be ordered twice.
    """
    new, email = checked.invoice, _is_email(conn, invoice_id)
    if not extraction or not new["total"]:
        return None
    goods = _words([line.name for line in extraction.items if line.kind == "product"])
    shop = {word for word in _words([new["vendor"] or ""]) if len(word) >= 5}
    taken = set()
    rows = conn.execute("SELECT * FROM invoices WHERE id != ? ORDER BY id", (invoice_id,)).fetchall()
    for row in rows:
        try:
            twin = json.loads(row["extracted_json"])["duplicate_of"]["invoice_id"]
        except (ValueError, LookupError, TypeError):
            continue
        if (store.paper(row["pdf_path"]) == "email") == email:
            taken.add(twin)
    number = store.alnum_key(new["invoice_no"])
    # The one with the same number first, if several have the same total.
    for row in sorted(rows, key=lambda r: not number or store.alnum_key(r["invoice_no"]) != number):
        days = _days_apart(new["date"], row["date"])
        if (
            row["id"] in taken or (store.paper(row["pdf_path"]) == "email") == email
            or days is None or days > SAME_PURCHASE_DAYS or not _close(new["total"], row["total"])
            or not _compatible(new["currency"], row["currency"])
            or not store.linked_item_ids(conn, row["id"])
        ):
            continue
        lines = _read(row, "items") or []
        if (
            bool(number) and number == store.alnum_key(row["invoice_no"])
            or len(goods & _words([li["name"] for li in lines if li["kind"] == "product"])) >= 2
            or days <= DUPLICATE_DAYS and bool(shop & _words([row["vendor"] or ""]))
        ):
            return row["id"]
    return None


def _same_credit_note(
    conn: sqlite3.Connection, invoice_id: int, checked: Assessment
) -> dict[str, Any] | None:
    """The same credit note, read before."""
    vendor = store.vendor_key(checked.invoice["vendor"])
    number = store.alnum_key(checked.invoice["invoice_no"])
    for other in conn.execute("SELECT * FROM invoices WHERE id < ? ORDER BY id", (invoice_id,)):
        if (
            vendor and number and store.vendor_key(other["vendor"]) == vendor
            and store.alnum_key(other["invoice_no"]) == number
            and _read(other, "document_type") == "credit_note"
        ):
            return {"invoice_id": other["id"]}
    return None


def _find_duplicate(
    conn: sqlite3.Connection, invoice_id: int, checked: Assessment, kind: str | None = None
) -> tuple[dict[str, Any] | None, bool]:
    """``(what it duplicates, whether that is certain)``.

    Certain: same vendor, number and total, and no contradicting date. The
    number alone is not enough, because a misread one (say, a customer number)
    would silently swallow every later invoice from that vendor.

    An order confirmation, a delivery note without prices and the second invoice
    of a prepaid order are certain once the items of that purchase are on file.
    """
    new = checked.invoice
    vendor, number = store.vendor_key(new.get("vendor")), store.alnum_key(new.get("invoice_no"))
    if not vendor:
        return None, False
    if kind == "other":
        delivered = _delivered(conn, invoice_id, checked)
        return ({"invoice_id": delivered}, True) if delivered else (None, False)
    possible: dict[str, Any] | None = None
    if same := _same_goods(conn, invoice_id, checked, kind):
        return {"invoice_id": same}, True

    others = conn.execute(
        "SELECT * FROM invoices WHERE id != ? AND vendor IS NOT NULL ORDER BY id", (invoice_id,)
    ).fetchall()
    copies = _copies(others, invoice_id)
    for other in others:
        if other["id"] in copies:
            continue  # settled by this one; the other way round too would lose the purchase
        has_items = bool(store.linked_item_ids(conn, other["id"]))
        if kind == "invoice" and not has_items and _read(other, "document_type") in (
            "order_confirmation", "other"
        ):
            continue  # the invoice is what counts; the order is settled by it
        same_vendor = store.vendor_key(other["vendor"]) == vendor
        same_number = bool(number) and store.alnum_key(other["invoice_no"]) == number
        same_total = _close(new["total"], other["total"]) and _compatible(
            new["currency"], other["currency"]
        )
        days = _days_apart(new["date"], other["date"])
        if same_vendor and same_number and same_total and not days:
            return {"invoice_id": other["id"]}, True
        # A prepaid order has an invoice for the advance and one with nothing left to pay.
        settled = kind == "order_confirmation" or checked.advance or checked.prepaid and _read(other, "total")
        if (
            settled and has_items and same_vendor and same_total
            and not _two_orders(conn, invoice_id, new, other)
            and days is not None and days <= SAME_PURCHASE_DAYS
        ):
            return {"invoice_id": other["id"]}, True
        if (
            (same_vendor and same_number)
            or (same_number and same_total)  # vendor spelled differently
            or (same_vendor and same_total and days is not None and days <= DUPLICATE_DAYS)
        ):
            possible = possible or {"invoice_id": other["id"]}
    if possible:
        return possible, False

    # Items added by hand have no invoice to compare with.
    prices = [new["total"], *(item["price"] for item in checked.items)]
    manual = conn.execute(
        """
        SELECT * FROM items WHERE vendor IS NOT NULL AND price IS NOT NULL
          AND id NOT IN (SELECT item_id FROM invoice_items)
          AND id NOT IN (SELECT item_id FROM invoices WHERE item_id IS NOT NULL)
        ORDER BY id
        """
    ).fetchall()
    for item in manual:
        days = _days_apart(new["date"], item["purchase_date"])
        if (
            store.vendor_key(item["vendor"]) == vendor
            and _compatible(new["currency"], item["currency"])
            and any(_close(price, item["price"]) for price in prices)
            and days is not None
            and days <= DUPLICATE_DAYS
        ):
            return {"item_id": item["id"]}, False
    return None, False


def _read(row: sqlite3.Row, key: str) -> Any:
    """What the model read in an earlier invoice, before any correction."""
    try:
        return json.loads(row["extracted_json"])["extraction"][key]
    except (ValueError, LookupError, TypeError):
        return None


def _close(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(a - b) <= DUPLICATE_AMOUNT + 1e-9


def _compatible(a: str | None, b: str | None) -> bool:
    return a is None or b is None or a == b


def _days_apart(a: str | None, b: str | None) -> int | None:
    """Days between two dates, or None if either is unknown."""
    try:
        return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)
    except (TypeError, ValueError):
        return None
