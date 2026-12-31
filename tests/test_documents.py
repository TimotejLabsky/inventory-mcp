"""Documents move to INVOICES_DIR, by year and month."""

from __future__ import annotations

from pathlib import Path

import pytest

from inventory_mcp import db, documents
from inventory_mcp.config import ConfigError, Settings, load_settings
from inventory_mcp.scheduler import ScanManager
from test_web import web  # noqa: F401

NAME = "2026-05-14_abc-1_0123456789ab_invoice.pdf"


@pytest.fixture
def settings(db_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    (tmp_path / "nas").mkdir()
    monkeypatch.setenv("INVOICES_DIR", str(tmp_path / "nas"))
    monkeypatch.setenv("ACCOUNTS_FILE", str(tmp_path / "none.yaml"))
    monkeypatch.setenv("GMAIL_TOKENS_FILE", str(tmp_path / "none.json"))
    return load_settings()


def save(settings: Settings, name: str = NAME, content: bytes = b"%PDF-1") -> Path:
    path = settings.invoices_dir / "2026" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    with db.connection() as conn:
        id = conn.execute("INSERT INTO invoices (source, pdf_path) VALUES ('email', ?)", (str(path),)).lastrowid
        conn.execute(
            "INSERT INTO gmail_attachments (mailbox, message_id, part_id, invoice_id, pdf_path, sha256, archived_at)"
            " VALUES ('m', ?, '1', ?, ?, 'x', 'now')", (name, id, str(path)))
    return path


def known_paths() -> set[str]:
    with db.connection() as conn:
        return {row[0] for row in conn.execute(
            "SELECT pdf_path FROM invoices UNION SELECT pdf_path FROM gmail_attachments")}


def test_moves_into_year_and_month_with_the_same_name(settings: Settings, tmp_path: Path) -> None:
    old = save(settings)
    assert documents.move(settings) == 1
    new = tmp_path / "nas/2026/05" / NAME
    assert new.read_bytes() == b"%PDF-1" and not old.exists()
    assert new.stat().st_mode & 0o777 == 0o644
    assert known_paths() == {str(new)}
    assert documents.move(settings) == 0


def test_cancellation_emails_move_too(settings: Settings, tmp_path: Path) -> None:
    path = settings.invoices_dir / "2026" / "2026-06-01_x_y_order.txt"
    path.parent.mkdir(parents=True)
    path.write_text("cancelled")
    with db.connection() as conn:
        conn.execute("INSERT INTO cancellations (mailbox, message_id, shop, date, text_path, created_at)"
                     " VALUES ('m', '1', 's', 'd', ?, 'now')", (str(path),))
    documents.move(settings)
    with db.connection() as conn:
        assert conn.execute("SELECT text_path FROM cancellations").fetchone()[0] == str(
            tmp_path / "nas/2026/06" / path.name)


def test_continues_after_a_stop_and_never_overwrites(settings: Settings, tmp_path: Path) -> None:
    old = save(settings)
    new = tmp_path / "nas/2026/05" / NAME
    new.parent.mkdir(parents=True)
    new.write_bytes(b"something else")
    with pytest.raises(OSError, match="another file"):
        documents.move(settings)
    assert old.exists() and new.read_bytes() == b"something else" and known_paths() == {str(old)}
    new.write_bytes(b"%PDF-1")  # copied, but stopped before the database knew
    assert documents.move(settings) == 1
    assert known_paths() == {str(new)} and not old.exists()


def test_a_missing_document_does_not_stop_the_others(settings: Settings) -> None:
    save(settings).unlink()
    save(settings, "2026-07-01_b_c_d.pdf")
    assert documents.move(settings) == 1


def test_scan_reports_a_folder_that_is_not_there(settings: Settings, tmp_path: Path) -> None:
    old = save(settings, content=b"not readable")
    (tmp_path / "nas").rmdir()
    manager = ScanManager()
    manager.start()
    manager.wait(30)
    assert any("INVOICES_DIR" in error for error in manager._last.errors)
    assert old.exists() and not (tmp_path / "nas").exists()


def test_page_shows_the_moved_document(settings: Settings, web) -> None:  # noqa: F811
    save(settings)
    assert web("GET", "/invoices/1/pdf").status_code == 200
    documents.move(settings)
    assert web("GET", "/invoices/1/pdf").content == b"%PDF-1"


def test_setting(db_file: Path) -> None:
    assert load_settings({}).archive_dir is None
    with pytest.raises(ConfigError, match="absolute"):
        load_settings({"INVOICES_DIR": "invoices"})
