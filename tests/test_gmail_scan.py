"""Incremental sync, archiving and idempotency against a fake Gmail service."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fake_gmail import DAY_MS, PDF, FakeGmail, make_message
from googleapiclient.discovery import build
from googleapiclient.http import HttpMockSequence

from inventory_mcp import db
from inventory_mcp.config import Account, ConfigError, Settings, load_settings
from inventory_mcp.gmail import client as gmail_client
from inventory_mcp.gmail import fetch
from inventory_mcp.gmail.client import GmailClient, GmailError, build_service, load_tokens

ACCOUNT = Account("personal", "me@example.com")


@pytest.fixture
def settings(db_file: Path) -> Settings:
    # A wide window keeps the fixed message dates inside the backfill.
    return load_settings({"INVENTORY_DB": str(db_file), "SCAN_BACKFILL_DAYS": "15000", "SCAN_BACKFILL_STEP_DAYS": "15000"})


@pytest.fixture
def gmail() -> FakeGmail:
    return FakeGmail()


def scan(gmail: FakeGmail, settings: Settings, account: Account = ACCOUNT) -> fetch.ScanResult:
    gmail.calls.clear()
    return fetch.scan_account(account, settings, lambda *_: gmail)


def rows(sql: str) -> list[dict]:
    with db.connection() as conn:
        return [dict(row) for row in conn.execute(sql)]


def cursor() -> str | None:
    found = rows("SELECT history_id FROM scan_state")
    return found[0]["history_id"] if found else None


def archived_files(settings: Settings) -> list[Path]:
    return sorted(p for p in settings.invoices_dir.rglob("*") if p.is_file())


def test_backfill_then_incremental(gmail: FakeGmail, settings: Settings) -> None:
    for i in range(5):  # spans several result pages
        gmail.deliver(make_message(f"m{i}"))
    gmail.deliver(make_message("other", subject="Hi", pdfs=(("doc.pdf", PDF),)))
    first = scan(gmail, settings)
    assert (first.mode, first.messages_seen, first.invoices_added, first.error) == (
        "backfill", 6, 5, None,
    )
    assert cursor() == "106"

    invoice = rows("SELECT * FROM invoices ORDER BY id")[0]
    assert (invoice["source"], invoice["account"]) == ("email", "personal")
    assert invoice["vendor"] is None and invoice["extracted_json"] is None
    path = Path(invoice["pdf_path"])
    assert path.parent == settings.invoices_dir / "2026"
    assert path.read_bytes() == PDF

    # Unchanged mailbox: nothing is fetched.
    again = scan(gmail, settings)
    assert (again.mode, again.messages_seen, again.invoices_added) == ("incremental", 0, 0)
    assert gmail.count("get") == gmail.count("list") == 0

    gmail.deliver(make_message("new"))
    third = scan(gmail, settings)
    assert (third.mode, third.messages_seen, third.invoices_added) == ("incremental", 1, 1)
    assert gmail.count("get") == 1
    assert cursor() == "107"


def test_backfill_window_and_limit(gmail: FakeGmail, db_file: Path) -> None:
    now_ms = int(time.time() * 1000)
    for age in (1, 2, 3, 40):
        gmail.deliver(make_message(f"age{age}", date_ms=now_ms - age * DAY_MS))
    env = {"INVENTORY_DB": str(db_file), "SCAN_BACKFILL_DAYS": "30"}
    limited = scan(gmail, load_settings({**env, "SCAN_BACKFILL_MAX_MESSAGES": "2"}))
    assert limited.messages_seen == 2
    assert "stopped at 2 messages" in (limited.warning or "")

    with db.connection() as conn:
        conn.execute("DELETE FROM scan_state")
    full = scan(gmail, load_settings({**env, "SCAN_BACKFILL_MAX_MESSAGES": "3"}))
    assert (full.messages_seen, full.invoices_added, full.warning) == (3, 1, None)


def test_old_mail_is_fetched_step_by_step(gmail: FakeGmail, db_file: Path) -> None:
    now_ms = int(time.time() * 1000)
    for age in (1, 40, 50, 80, 200):
        gmail.deliver(make_message(f"age{age}", date_ms=now_ms - age * DAY_MS))
    settings = load_settings({
        "INVENTORY_DB": str(db_file), "SCAN_BACKFILL_DAYS": "100", "SCAN_BACKFILL_STEP_DAYS": "30",
    })

    def older() -> fetch.ScanResult | None:
        return fetch.scan_older(ACCOUNT, settings, lambda *_: gmail)

    assert older() is None  # new mail comes first
    assert scan(gmail, settings).invoices_added == 1
    before = cursor()
    gmail.deliver(make_message("new", date_ms=now_ms))
    gmail.errors[("get", "age40")] = 400
    assert "age40" in (older().error or "")
    gmail.errors.clear()
    assert [older().invoices_added for _ in range(3)] == [1, 1, 0]  # age50 is there already
    assert older() is None
    assert cursor() == before
    # Mail that arrived meanwhile is still found.
    again = scan(gmail, settings)
    assert (again.mode, again.invoices_added) == ("incremental", 1)


def test_multiple_pdfs_in_one_message(gmail: FakeGmail, settings: Settings) -> None:
    gmail.deliver(make_message("m1", pdfs=(("a.pdf", PDF), ("a.pdf", PDF), ("b.pdf", PDF + b"2"))))
    assert scan(gmail, settings).invoices_added == 3
    keys = [r["dedupe_key"] for r in rows("SELECT dedupe_key FROM invoices")]
    assert len(set(keys)) == 3
    assert len(archived_files(settings)) == 3


def test_rescan_after_lost_cursor_adds_nothing(gmail: FakeGmail, settings: Settings) -> None:
    """Also when extraction has meanwhile rewritten or removed the rows."""
    gmail.deliver(make_message("m1"))
    gmail.deliver(make_message("m2"))
    scan(gmail, settings)
    with db.connection() as conn:
        conn.execute("DELETE FROM scan_state")
        conn.execute("UPDATE invoices SET dedupe_key = 'rewritten' WHERE id = 1")
        conn.execute("DELETE FROM invoices WHERE id = 2")
    result = scan(gmail, settings)
    assert (result.mode, result.invoices_added) == ("backfill", 0)
    assert len(rows("SELECT * FROM invoices")) == 1


def test_expired_history_resyncs_since_last_success(gmail: FakeGmail, settings: Settings) -> None:
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    scan(gmail, settings)
    with db.connection() as conn:
        conn.execute(
            "UPDATE scan_state SET last_scan_at = ?", ((now - timedelta(days=10)).isoformat(),)
        )
    gmail.deliver(make_message("missed", date_ms=now_ms - 9 * DAY_MS))
    gmail.deliver(make_message("ancient", date_ms=now_ms - 30 * DAY_MS))
    gmail.oldest_history_id = 1000
    result = scan(gmail, settings)
    assert (result.mode, result.messages_seen, result.invoices_added) == ("resync", 1, 1)
    assert cursor() == "102"


def test_failed_message_holds_cursor_but_not_others(gmail: FakeGmail, settings: Settings) -> None:
    scan(gmail, settings)
    before = cursor()
    gmail.deliver(make_message("bad"))
    gmail.deliver(make_message("good"))
    gmail.errors[("attachment", "bad")] = 400
    result = scan(gmail, settings)
    assert result.invoices_added == 1
    assert "bad" in (result.error or "")
    assert cursor() == before

    gmail.errors.clear()
    retry = scan(gmail, settings)
    assert (retry.invoices_added, retry.error) == (1, None)
    assert cursor() == "102"


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_mailbox_level_error_stops_scan(gmail: FakeGmail, settings: Settings, status: int) -> None:
    gmail.deliver(make_message("m1"))
    gmail.deliver(make_message("m2"))
    gmail.errors[("get", None)] = status
    result = scan(gmail, settings)
    assert str(status) in (result.error or "")
    assert gmail.count("get") == 1
    assert cursor() is None


def test_disk_failure_holds_cursor(
    gmail: FakeGmail, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object) -> None:
        raise OSError("disk full")

    gmail.deliver(make_message("m1"))
    monkeypatch.setattr(fetch.os, "replace", full)
    assert scan(gmail, settings).error
    assert cursor() is None
    assert rows("SELECT * FROM invoices") == []
    assert archived_files(settings) == []  # no temporary files left behind


def test_deleted_message_and_fake_pdf_are_skipped(gmail: FakeGmail, settings: Settings) -> None:
    gmail.deliver(make_message("m1", pdfs=(("invoice.pdf", b"<html>"),)))
    scan(gmail, settings)
    gmail.deliver(make_message("gone"))
    del gmail.messages_by_id["gone"]
    result = scan(gmail, settings)
    assert (result.error, result.invoices_added) == (None, 0)
    assert cursor() == "102"
    assert archived_files(settings) == []


def test_token_of_another_mailbox_is_refused(gmail: FakeGmail, settings: Settings) -> None:
    gmail.email = "someone@example.com"
    assert "different mailbox" in (scan(gmail, settings).error or "")
    assert cursor() is None


@pytest.mark.parametrize(
    "name",
    [
        "../../etc/passwd", "/abs/path.pdf", "..\\..\\x.pdf", "..", "", ".pdf",
        "a\x00b\n.pdf", "ž" * 999,
    ],
)
def test_hostile_filenames_stay_in_archive(gmail: FakeGmail, settings: Settings, name: str) -> None:
    raw = make_message("m1", pdfs=((name, PDF),))
    raw["payload"]["parts"][1]["mimeType"] = "application/pdf"
    gmail.deliver(raw)
    assert scan(gmail, settings).invoices_added == 1
    (path,) = archived_files(settings)
    assert path.resolve().parent == (settings.invoices_dir / "2026").resolve()
    assert path.name.startswith("2026-01-05_m1-1_") and path.suffix == ".pdf"
    assert len(path.name) < 200


def test_year_uses_local_time(gmail: FakeGmail, settings: Settings) -> None:
    new_year_utc = datetime(2025, 12, 31, 23, 30, tzinfo=timezone.utc)
    gmail.deliver(make_message("m1", date_ms=int(new_year_utc.timestamp() * 1000)))
    scan(gmail, settings)
    assert archived_files(settings)[0].parent.name == "2026"


# --- tokens and the real API client -------------------------------------------


def write_tokens(path: Path) -> None:
    info = {"refresh_token": "r", "client_id": "c", "client_secret": "s"}
    path.write_text(json.dumps({"accounts": {"Me@Example.com": info}}))


def test_load_tokens_errors_do_not_leak(tmp_path: Path) -> None:
    path = tmp_path / "tokens.json"
    with pytest.raises(ConfigError, match="not found"):
        load_tokens(path)
    for text in ('{"refresh_token": "s3cret"', '{"refresh_token": "s3cret"}'):
        path.write_text(text)
        with pytest.raises(ConfigError) as caught:
            load_tokens(path)
        assert "s3cret" not in str(caught.value)


def test_scan_with_read_only_tokens_mount(
    gmail: FakeGmail, db_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production mounts the tokens from a Secret: file and directory read-only."""
    mount = tmp_path / "mount"
    mount.mkdir()
    tokens = mount / "gmail-tokens.json"
    write_tokens(tokens)
    before = (tokens.read_bytes(), tokens.stat().st_mtime_ns)
    settings = load_settings(
        {
            "INVENTORY_DB": str(db_file),
            "GMAIL_TOKENS_FILE": str(tokens),
            "SCAN_BACKFILL_DAYS": "15000", "SCAN_BACKFILL_STEP_DAYS": "15000",
        }
    )
    refreshed = []

    def refresh(self: gmail_client.Credentials, request: object) -> None:
        self.token = "access"
        refreshed.append(self.scopes)

    monkeypatch.setattr(gmail_client.Credentials, "refresh", refresh)
    monkeypatch.setattr(gmail_client, "build", lambda *_, **__: gmail)
    gmail.deliver(make_message("m1"))
    tokens.chmod(0o444)
    mount.chmod(0o555)
    try:
        result = fetch.scan_account(ACCOUNT, settings, build_service)
        # Compared as well because root (some CI runners) ignores the modes.
        assert [p.name for p in mount.iterdir()] == [tokens.name]
        assert (tokens.read_bytes(), tokens.stat().st_mtime_ns) == before
    finally:
        mount.chmod(0o755)
    assert (result.error, result.invoices_added) == (None, 1)
    assert refreshed == [gmail_client.SCOPES]


def test_build_service_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "tokens.json"
    write_tokens(path)
    settings = load_settings({"GMAIL_TOKENS_FILE": str(path)})
    with pytest.raises(ConfigError, match="no Gmail token"):
        build_service(Account("x", "x@example.com"), settings)

    def rejected(self: object, request: object) -> None:
        raise gmail_client.RefreshError("invalid_grant", {"detail": "s3cret"})

    monkeypatch.setattr(gmail_client.Credentials, "refresh", rejected)
    with pytest.raises(GmailError, match="oauth_bootstrap") as caught:
        build_service(ACCOUNT, settings)
    assert "s3cret" not in str(caught.value)


def test_requests_are_valid_for_the_real_client() -> None:
    """googleapiclient validates parameter names against its bundled API description."""
    http = HttpMockSequence(
        [
            ({"status": "200"}, '{"emailAddress": "me@example.com", "historyId": "7"}'),
            ({"status": "200"}, '{"messages": [{"id": "a"}]}'),
            ({"status": "200"}, '{"history": [{"messagesAdded": [{"message": {"id": "b"}}]}]}'),
            ({"status": "200"}, '{"id": "a"}'),
            ({"status": "200"}, '{"data": "JVBERi0"}'),
            ({"status": "404"}, "{}"),
        ]
    )
    client = GmailClient(build("gmail", "v1", http=http, cache_discovery=False))
    assert client.profile()["historyId"] == "7"
    assert client.search("filename:pdf after:1", 10) == (["a"], False)
    assert client.added_since("5") == ["b"]
    assert client.message("a") == {"id": "a"}
    assert client.attachment("a", "x") == b"%PDF-"
    with pytest.raises(GmailError) as caught:
        client.added_since("1")
    assert caught.value.status == 404
