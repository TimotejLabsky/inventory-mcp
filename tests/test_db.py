"""T1.1 — schema, migration runner, WAL mode, single-writer guard."""

from __future__ import annotations

from pathlib import Path

import pytest

from inventory_mcp import db

# Expected schema (column name and order).
EXPECTED_SCHEMA: dict[str, list[str]] = {
    "rates": ["day", "currency", "per_euro"],
    "items": [
        "id", "name", "category", "brand", "model", "serial",
        "purchase_date", "price", "currency", "vendor", "warranty_until",
        "location", "status", "ref", "notes", "created_at", "updated_at",
        "quantity", "tags", "remaining", "given_to", "kept_on",
    ],
    "invoices": [
        "id", "item_id", "source", "account", "vendor", "invoice_no",
        "date", "total", "currency", "pdf_path", "extracted_json",
        "confidence", "dedupe_key", "created_at",
    ],
    "pending": [
        "id", "kind", "payload_json", "reason", "confidence", "status",
        "created_at", "resolved_at",
    ],
    "invoice_items": ["invoice_id", "item_id"],
    "scan_state": ["account", "history_id", "last_scan_at", "items_seen", "backfill_days", "orders_days"],
    "gmail_attachments": [
        "mailbox", "message_id", "part_id", "invoice_id", "pdf_path", "sha256", "archived_at",
    ],
    "cancellations": [
        "id", "mailbox", "message_id", "account", "shop", "date", "text_path", "invoice_id",
        "pending_id", "created_at",
    ],
    "categories": ["name", "description", "years"],
    "scan_runs": [
        "id", "job_id", "mailbox", "trigger", "mode", "status", "started_at", "finished_at",
        "messages_seen", "invoices_added", "warning", "error",
    ],
}

LATEST = max(int(path.name[:4]) for path in db.MIGRATIONS_DIR.glob("*.sql"))


def test_fresh_migrate_creates_schema(tmp_path: Path) -> None:
    path = tmp_path / "inv.db"
    version = db.migrate(path)
    assert version == LATEST

    with db.connection(path) as conn:
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert tables == set(EXPECTED_SCHEMA)
        for table, columns in EXPECTED_SCHEMA.items():
            info = conn.execute(f"PRAGMA table_info({table})").fetchall()
            assert [row["name"] for row in info] == columns, f"column mismatch in {table}"
        assert db.current_version(conn) == LATEST


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "inv.db"
    db.migrate(path)
    with db.connection(path) as conn:
        conn.execute("INSERT INTO items (name) VALUES ('keep me')")

    # Re-running on an existing, populated database changes nothing.
    assert db.migrate(path) == LATEST
    assert db.migrate(path) == LATEST
    with db.connection(path) as conn:
        assert db.current_version(conn) == LATEST
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1


def test_invoice_items_migration_keeps_existing_links(tmp_path: Path) -> None:
    path = tmp_path / "inv.db"
    with db.connection(path) as conn:
        conn.executescript((db.MIGRATIONS_DIR / "0001_init.sql").read_text(encoding="utf-8"))
        conn.execute("PRAGMA user_version = 1")
        conn.execute("INSERT INTO items (id, name) VALUES (5, 'Drill')")
        conn.execute("INSERT INTO invoices (id, item_id) VALUES (7, 5), (8, NULL)")
    db.migrate(path)
    with db.connection(path) as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM invoice_items")] == [(7, 5)]


def test_migrate_creates_parent_directory(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "dir" / "inv.db"
    db.migrate(path)
    assert path.exists()


def test_wal_mode_and_busy_timeout(tmp_path: Path) -> None:
    path = tmp_path / "inv.db"
    db.migrate(path)
    with db.connection(path) as conn:
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == db.BUSY_TIMEOUT_MS
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_writer_lock_refuses_second_writer(tmp_path: Path) -> None:
    path = tmp_path / "inv.db"
    db.migrate(path)
    lock_path = path.with_suffix(path.suffix + ".lock")

    with db.writer_lock(path):
        assert lock_path.exists()
        with pytest.raises(db.WriterLockHeld):
            with db.writer_lock(path):
                pass  # pragma: no cover — must not be reached

    # Released: a new acquisition succeeds.
    with db.writer_lock(path):
        pass


def test_writer_lock_is_per_database(tmp_path: Path) -> None:
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    db.migrate(a)
    db.migrate(b)
    with db.writer_lock(a):
        with db.writer_lock(b):  # different database → different lock file
            pass


def test_db_path_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(db.DB_ENV_VAR, str(tmp_path / "custom.db"))
    assert db.db_path() == tmp_path / "custom.db"
    monkeypatch.delenv(db.DB_ENV_VAR)
    assert db.db_path() == Path(db.DEFAULT_DB_PATH)
