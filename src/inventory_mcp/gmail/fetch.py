"""Archive invoice PDFs and record them; one account's scan end to end.

Order of durability: PDF file (fsync) → ``invoices`` + ledger rows (one
transaction per message) → history cursor. A crash at any point only causes
work to be repeated, never lost. Extraction is a separate, later step.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import tempfile
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from inventory_mcp import db
from inventory_mcp.config import Account, ConfigError, Settings, local_timezone
from inventory_mcp.gmail import orders
from inventory_mcp.gmail.client import (
    GmailClient,
    GmailError,
    ServiceFactory,
    decode_base64url,
    find_between,
    find_changes,
)
from inventory_mcp.gmail.detect import Message, is_invoice, parse_message
from inventory_mcp.store import EMAIL_SUFFIX

logger = logging.getLogger(__name__)

MAX_NAME_CHARS = 80


@dataclass
class ScanResult:
    """Outcome of one account scan, as stored in ``scan_runs``."""

    mode: str | None = None
    messages_seen: int = 0
    invoices_added: int = 0
    warning: str | None = None
    error: str | None = None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_filename(name: str, suffix: str = ".pdf") -> str:
    """Reduce an untrusted attachment name to a harmless file name."""
    name = re.split(r"[/\\]", name)[-1]
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    stem = re.sub(r"\.pdf$", "", ascii_name, flags=re.IGNORECASE)
    stem = re.sub(r"[^A-Za-z0-9-]+", "_", stem)[:MAX_NAME_CHARS].strip("_-")
    return f"{stem or 'attachment'}{suffix}"


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def archive_pdf(
    invoices_dir: Path, message: Message, part_id: str, filename: str, content: bytes,
    suffix: str = ".pdf",
) -> Path:
    """Durably write one PDF or email text under ``invoices_dir/YYYY/`` and return its path.

    The name is derived from message, part and content, so repeating the call
    yields the same file and different content never overwrites it.
    """
    received = (
        datetime.now(timezone.utc)
        if message.internal_date_ms is None
        else datetime.fromtimestamp(message.internal_date_ms / 1000, timezone.utc)
    ).astimezone(local_timezone())
    key = re.sub(r"[^A-Za-z0-9]+", "-", f"{message.id}-{part_id}")
    digest = hashlib.sha256(content).hexdigest()[:12]
    year_dir = invoices_dir / f"{received.year:04d}"
    target = year_dir / f"{received:%Y-%m-%d}_{key}_{digest}_{safe_filename(filename, suffix)}"

    year_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=year_dir, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    for directory in (year_dir, invoices_dir, invoices_dir.parent):
        _fsync_dir(directory)
    return target


def _already_archived(settings: Settings, mailbox: str, message_id: str) -> bool:
    # All parts of a message are recorded in one transaction: any row means all.
    with db.connection(settings.db_path) as conn:
        return (
            conn.execute(
                "SELECT 1 FROM gmail_attachments WHERE mailbox = ? AND message_id = ? LIMIT 1",
                (mailbox, message_id),
            ).fetchone()
            is not None
        )


def _record(
    conn: sqlite3.Connection, account: Account, message_id: str, part_id: str, path: Path, sha: str
) -> None:
    now = utc_now()
    invoice_id = conn.execute(
        "INSERT INTO invoices (source, account, pdf_path, dedupe_key, created_at) "
        "VALUES ('email', ?, ?, ?, ?)",
        (account.name, str(path), f"gmail:{account.email}:{message_id}:{part_id}", now),
    ).lastrowid
    conn.execute(
        "INSERT INTO gmail_attachments "
        "(mailbox, message_id, part_id, invoice_id, pdf_path, sha256, archived_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (account.email, message_id, part_id, invoice_id, str(path), sha, now),
    )


def ingest_message(
    client: GmailClient, account: Account, settings: Settings, message_id: str
) -> int:
    """Archive the PDFs of one message if it is an invoice; return rows added."""
    if _already_archived(settings, account.email, message_id):
        return 0
    try:
        raw = client.message(message_id)
    except GmailError as exc:
        if exc.status == 404:
            return 0  # deleted since it was listed
        raise
    message = parse_message(raw)
    if settings.order_emails and orders.is_cancellation(message, account):
        _keep_cancellation(account, settings, message)  # it may still tell what was ordered
    if not message.pdfs and settings.order_emails and orders.is_order(message, account):
        return _ingest_order(account, settings, message)
    if not is_invoice(message, account, settings.shop_domains):
        return 0

    archived: list[tuple[str, Path, str]] = []
    for pdf in message.pdfs:
        if pdf.attachment_id:
            content = client.attachment(message_id, pdf.attachment_id)
        else:
            content = decode_base64url(pdf.inline_data or "")
        if b"%PDF-" not in content[:1024]:
            logger.warning("message %s part %s is not a PDF; skipped", message_id, pdf.part_id)
            continue
        path = archive_pdf(settings.invoices_dir, message, pdf.part_id, pdf.filename, content)
        archived.append((pdf.part_id, path, hashlib.sha256(content).hexdigest()))

    with db.connection(settings.db_path) as conn:
        for part_id, path, sha in archived:
            _record(conn, account, message_id, part_id, path, sha)
    return len(archived)


def _keep_cancellation(account: Account, settings: Settings, message: Message) -> None:
    """Archive an email about a cancelled order; ``cancellations`` finds the order."""
    path = archive_pdf(
        settings.invoices_dir, message, "cancelled", message.subject, orders.document(message), EMAIL_SUFFIX
    )
    with db.connection(settings.db_path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO cancellations "
            "(mailbox, message_id, account, shop, date, text_path, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (account.email, message.id, account.name, message.sender_domain, orders.received(message),
             str(path), utc_now()),
        )


def _ingest_order(account: Account, settings: Settings, message: Message) -> int:
    """Archive the email about an order; a fuller one replaces it until it is settled.

    Old mail comes a year at a time, so the order itself may come after a later
    email about it, such as a reminder, was read.
    """
    # The key goes in the ledger as the part, so later changes to the invoice
    # cannot bring the order back.
    key = orders.order_key(message)
    part = f"order:{key}"
    with db.connection(settings.db_path) as conn:
        known = conn.execute(
            "SELECT a.invoice_id, a.pdf_path, i.id IS NOT NULL AND ("
            "  i.extracted_json IS NULL"
            "  OR EXISTS (SELECT 1 FROM pending AS p WHERE p.status = 'open'"
            "    AND json_extract(p.payload_json, '$.invoice_id') = i.id)"
            "  OR json_extract(i.extracted_json, '$.outcome') = 'nothing'"
            "    AND json_array_length(i.extracted_json, '$.extraction.items') = 0"
            "    AND NOT EXISTS (SELECT 1 FROM invoice_items AS l WHERE l.invoice_id = i.id)"
            ") AS unsettled "
            "FROM gmail_attachments AS a LEFT JOIN invoices AS i ON i.id = a.invoice_id "
            "WHERE a.mailbox = ? AND a.part_id = ? LIMIT 1", (account.email, part),
        ).fetchone()
    content = orders.document(message)
    if known:
        path = Path(known["pdf_path"])
        if known["unsettled"] and path.is_file() and orders.fuller(
            content.decode(), path.read_text(encoding="utf-8"), key
        ):
            path = archive_pdf(
                settings.invoices_dir, message, "email", message.subject, content, EMAIL_SUFFIX
            )
            with db.connection(settings.db_path) as conn:
                conn.execute(
                    "UPDATE invoices SET pdf_path = ?, extracted_json = NULL WHERE id = ?",
                    (str(path), known["invoice_id"]),
                )
                conn.execute(
                    "DELETE FROM pending WHERE status = 'open' "
                    "AND json_extract(payload_json, '$.invoice_id') = ?", (known["invoice_id"],),
                )
                conn.execute(
                    "UPDATE gmail_attachments SET pdf_path = ?, sha256 = ? WHERE mailbox = ? AND part_id = ?",
                    (str(path), hashlib.sha256(content).hexdigest(), account.email, part),
                )
        return 0
    path = archive_pdf(
        settings.invoices_dir, message, "email", message.subject, content, EMAIL_SUFFIX
    )
    with db.connection(settings.db_path) as conn:
        _record(conn, account, message.id, part, path, hashlib.sha256(content).hexdigest())
    return 1


def scan_account(
    account: Account, settings: Settings, service_factory: ServiceFactory
) -> ScanResult:
    """Scan one mailbox. Errors are returned in the result, not raised.

    The history cursor advances only if every listed message was handled, so
    a failed message is retried by the next scan.
    """
    result = ScanResult()
    return _reported(
        account, result, lambda: _scan(account, settings, service_factory, result)
    )


def _reported(account: Account, result: ScanResult, work: Callable[[], None]) -> ScanResult:
    try:
        work()
    except (GmailError, ConfigError) as exc:
        result.error = str(exc)
    except Exception as exc:
        logger.exception("scan of account %s failed", account.name)
        result.error = f"unexpected {type(exc).__name__}"
    return result


def _scan(
    account: Account, settings: Settings, service_factory: ServiceFactory, result: ScanResult
) -> None:
    started = datetime.now(timezone.utc)
    client = GmailClient(service_factory(account, settings))
    with db.connection(settings.db_path) as conn:
        state = conn.execute(
            "SELECT history_id, last_scan_at, backfill_days, orders_days FROM scan_state WHERE account = ?",
            (account.email,),
        ).fetchone()
    history_id, last_scan_at, depth, orders_depth = tuple(state) if state else (None, None, 0, 0)
    changes = find_changes(client, account, settings, history_id, last_scan_at, started)
    result.mode = changes.mode
    if not _ingest_all(client, account, settings, changes.message_ids, changes.truncated, result):
        return

    if changes.mode == "backfill":
        first = min(settings.backfill_step_days, settings.backfill_days)
        depth = max(depth, first)
        orders_depth = max(orders_depth, first if settings.order_emails else 0)
    with db.connection(settings.db_path) as conn:
        conn.execute(
            """
            INSERT INTO scan_state
                (account, history_id, last_scan_at, items_seen, backfill_days, orders_days)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (account) DO UPDATE SET history_id = excluded.history_id,
                last_scan_at = excluded.last_scan_at, items_seen = excluded.items_seen,
                backfill_days = excluded.backfill_days, orders_days = excluded.orders_days
            """,
            (
                account.email, changes.history_id, started.isoformat(timespec="seconds"),
                result.messages_seen, depth, orders_depth,
            ),
        )


def _ingest_all(
    client: GmailClient, account: Account, settings: Settings, message_ids: list[str],
    truncated: bool, result: ScanResult,
) -> bool:
    """Examine every message; False if some have to be tried again."""
    if truncated:
        result.warning = (
            f"{result.mode} stopped at {settings.backfill_max_messages} messages; older mail "
            "was not examined (SCAN_BACKFILL_MAX_MESSAGES)"
        )
    failed: list[str] = []
    for message_id in message_ids:
        try:
            result.invoices_added += ingest_message(client, account, settings, message_id)
        except Exception as exc:
            if isinstance(exc, GmailError) and exc.fatal:
                raise
            logger.exception("message %s of account %s failed", message_id, account.name)
            failed.append(message_id)
        result.messages_seen += 1
    if failed:
        result.error = (
            f"{len(failed)} message(s) could not be archived and will be retried: "
            + ", ".join(failed[:5])
        )
        return False
    return True


def scan_older(
    account: Account, settings: Settings, service_factory: ServiceFactory
) -> ScanResult | None:
    """Fetch the next step of old mail; None once all of it was searched.

    New mail is not touched, so the history cursor stays where it is.
    """
    with db.connection(settings.db_path) as conn:
        state = conn.execute(
            "SELECT backfill_days, orders_days FROM scan_state WHERE account = ?", (account.email,)
        ).fetchone()
    if state is None:
        return None  # the first scan has not succeeded yet
    depth, orders_depth = state
    done = min(depth, orders_depth) if settings.order_emails else depth
    if done >= settings.backfill_days:
        return None
    goal = min(done + settings.backfill_step_days, settings.backfill_days)
    result = ScanResult(mode="backfill")

    def step() -> None:
        now = datetime.now(timezone.utc)
        client = GmailClient(service_factory(account, settings))
        ids, truncated = find_between(
            client, settings, now - timedelta(days=goal), now - timedelta(days=done)
        )
        if _ingest_all(client, account, settings, ids, truncated, result):
            with db.connection(settings.db_path) as conn:
                conn.execute(
                    "UPDATE scan_state SET backfill_days = ?, orders_days = ? WHERE account = ?",
                    (max(depth, goal), max(orders_depth, goal if settings.order_emails else 0),
                     account.email),
                )

    return _reported(account, result, step)
