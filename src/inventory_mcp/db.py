"""SQLite access layer: schema, tiny versioned-SQL migration runner, WAL.

Design rules:

- stdlib ``sqlite3`` only, no ORM.
- Migrations are versioned SQL files in ``migrations/`` (``NNNN_name.sql``);
  the applied version is tracked in ``PRAGMA user_version``. Re-running
  ``migrate()`` on a fresh or existing database is a no-op.
- Every connection runs in WAL mode with a busy timeout, so the MCP server
  (readers + one writer) and the APScheduler scan can share the file safely.
- Single-writer guard: ``writer_lock()`` holds an advisory ``flock`` on a
  lock file next to the database and refuses a second writer process.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)

DB_ENV_VAR = "INVENTORY_DB"
DEFAULT_DB_PATH = "/data/inventory.db"
"""Production database location (a persistent volume); overridable via env."""

BUSY_TIMEOUT_MS = 5000
"""How long a connection waits for a lock before failing with SQLITE_BUSY."""

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_RE = re.compile(r"^(\d{4})_.*\.sql$")


class WriterLockHeld(RuntimeError):
    """Raised when another process already holds the single-writer lock."""


def db_path(env: dict[str, str] | None = None) -> Path:
    """Resolve the database path from the environment (default /data/inventory.db)."""
    env = os.environ if env is None else env
    return Path(env.get(DB_ENV_VAR) or DEFAULT_DB_PATH)


def connect(path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """Open a configured connection: WAL, busy timeout, foreign keys, Row factory.

    The caller owns the connection; prefer the :func:`connection` context
    manager which closes it afterwards.
    """
    path = Path(path) if path is not None else db_path()
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    journal_mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
    if str(journal_mode).lower() != "wal":
        # WAL is persistent per database file; failing to switch means the
        # volume does not support it (e.g. some network filesystems).
        logger.warning("database %s is not in WAL mode (got %r)", path, journal_mode)
    return conn


@contextmanager
def connection(path: str | os.PathLike[str] | None = None) -> Iterator[sqlite3.Connection]:
    """Context manager around :func:`connect`: commits on success, rolls back
    on error, and always closes the connection."""
    conn = connect(path)
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        conn.close()


@contextmanager
def writer_lock(path: str | os.PathLike[str] | None = None) -> Iterator[Path]:
    """Advisory single-writer guard: hold ``flock`` on ``<db>.lock`` for the block.

    Raises :class:`WriterLockHeld` immediately if another process holds the
    lock. The lock is released when the context exits (the fd is closed).
    """
    path = Path(path) if path is not None else db_path()
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise WriterLockHeld(
                f"another process holds the writer lock for {path} ({lock_path})"
            ) from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield lock_path
    finally:
        os.close(fd)


def current_version(conn: sqlite3.Connection) -> int:
    """Return the schema version recorded in ``PRAGMA user_version``."""
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _pending_migrations() -> list[tuple[int, Path]]:
    """Migration files on disk as ``(version, path)``, sorted by version."""
    found: list[tuple[int, Path]] = []
    for entry in MIGRATIONS_DIR.iterdir():
        match = _MIGRATION_RE.match(entry.name)
        if match:
            found.append((int(match.group(1)), entry))
    found.sort()
    return found


def migrate(path: str | os.PathLike[str] | None = None) -> int:
    """Apply all migrations newer than the current version; return the new version.

    Idempotent: a fresh database gets the full schema, an existing one is only
    touched when new migration files appear. ``executescript`` runs each file
    outside an explicit transaction, so migration files must use
    ``CREATE TABLE IF NOT EXISTS`` — a half-applied migration leaves
    ``user_version`` behind and the next run safely retries it.
    """
    path = Path(path) if path is not None else db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        version = current_version(conn)
        for mig_version, mig_path in _pending_migrations():
            if mig_version <= version:
                continue
            logger.info("applying migration %s", mig_path.name)
            conn.executescript(mig_path.read_text(encoding="utf-8"))
            conn.execute(f"PRAGMA user_version = {mig_version}")
            version = mig_version
        return version
    finally:
        conn.close()
