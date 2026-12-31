"""Keeps invoices and order emails in a folder of the user's choice.

New documents are first saved next to the database, so a scan does not depend on a
network drive. After it they move to ``INVOICES_DIR/YYYY/MM/``, with the same name.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

from inventory_mcp import db
from inventory_mcp.config import Settings, local_timezone

logger = logging.getLogger(__name__)

_COLUMNS = (("invoices", "pdf_path"), ("gmail_attachments", "pdf_path"), ("cancellations", "text_path"))


def _waiting(conn: sqlite3.Connection, settings: Settings) -> list[Path]:
    """Known documents that are still next to the database."""
    paths = {
        Path(row[0]) for table, column in _COLUMNS
        for row in conn.execute(f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL")
    }
    return sorted(p for p in paths if p.is_relative_to(settings.invoices_dir))


def _month_folder(path: Path) -> str:
    """Names start with the day the email came."""
    if match := re.match(r"(\d{4})-(\d\d)-\d\d_", path.name):
        return f"{match[1]}/{match[2]}"
    return f"{datetime.fromtimestamp(path.stat().st_mtime, local_timezone()):%Y/%m}"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _copy(source: Path, target: Path) -> None:
    """Copy durably and check the result; an existing different file is left alone."""
    content = source.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if target.exists():
        if _digest(target) != digest:
            raise OSError("another file with this name is already there")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(name, 0o644)  # other programs may read it
        if _digest(Path(name)) != digest:
            raise OSError("the copy differs from the original")
        os.replace(name, target)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def move(settings: Settings) -> int:
    """Move documents to ``INVOICES_DIR``; return how many.

    Each one is copied and checked, then the database points to it, and only then the
    original is deleted: a stop in between leaves a document twice, never lost.
    Raises ``OSError`` if the folder cannot be used; the rest stays for the next time.
    """
    root = settings.archive_dir
    if root is None:
        return 0
    if not root.is_dir():  # do not create it: a drive may not be mounted
        raise FileNotFoundError("INVOICES_DIR is not there")
    with db.connection(settings.db_path) as conn:
        waiting = _waiting(conn, settings)
    moved = 0
    for path in waiting:
        if not path.is_file():
            logger.warning("a document is missing: %s", path.name)
            continue
        target = root / _month_folder(path) / path.name
        _copy(path, target)
        with db.connection(settings.db_path) as conn:
            for table, column in _COLUMNS:
                conn.execute(
                    f"UPDATE {table} SET {column} = ? WHERE {column} = ?", (str(target), str(path))
                )
        path.unlink()
        moved += 1
    if moved:
        logger.info("%d documents moved to INVOICES_DIR", moved)
    return moved
