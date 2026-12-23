"""Scan manager, extraction hand-over, cron wiring and the MCP scan tools."""

from __future__ import annotations

import json
import time
import sys
import threading
from datetime import datetime
from pathlib import Path
from types import ModuleType
from zoneinfo import ZoneInfo

import pytest
from fake_gmail import FakeGmail, make_message
from mcp.server.mcpserver.exceptions import ToolError

from inventory_mcp import db, scheduler, server
from inventory_mcp.config import ConfigError
from inventory_mcp.scheduler import ScanManager, cron_trigger

EMAILS = {"one": "one@example.com", "two": "two@example.com"}


@pytest.fixture
def env(db_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated configuration without accounts or tokens; no extraction module."""
    monkeypatch.setenv("ACCOUNTS_FILE", str(tmp_path / "accounts.yaml"))
    monkeypatch.setenv("GMAIL_TOKENS_FILE", str(tmp_path / "tokens.json"))
    monkeypatch.setenv("SCAN_BACKFILL_DAYS", "15000")
    monkeypatch.setenv("SCAN_BACKFILL_STEP_DAYS", "15000")
    monkeypatch.delenv("SCAN_CRON", raising=False)
    monkeypatch.setitem(sys.modules, scheduler.EXTRACT_MODULE, None)  # import fails
    return tmp_path


def write_config(directory: Path) -> None:
    accounts = "".join(f"  - {{name: {n}, email: {e}}}\n" for n, e in EMAILS.items())
    (directory / "accounts.yaml").write_text("accounts:\n" + accounts)
    tokens = {"accounts": {email: {} for email in EMAILS.values()}}
    (directory / "tokens.json").write_text(json.dumps(tokens))


@pytest.fixture
def boxes(env: Path) -> dict[str, FakeGmail]:
    write_config(env)
    return {name: FakeGmail(email) for name, email in EMAILS.items()}


@pytest.fixture
def manager(boxes: dict[str, FakeGmail], monkeypatch: pytest.MonkeyPatch) -> ScanManager:
    manager = ScanManager(lambda account, settings: boxes[account.name])
    monkeypatch.setattr(server, "scan_manager", manager)
    return manager


def install_extractor(monkeypatch: pytest.MonkeyPatch, process: object) -> None:
    module = ModuleType(scheduler.EXTRACT_MODULE)
    module.process_invoice = process  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "inventory_mcp.extract", ModuleType("inventory_mcp.extract"))
    monkeypatch.setitem(sys.modules, scheduler.EXTRACT_MODULE, module)


def run(manager: ScanManager, account: str | None = None) -> dict:
    assert manager.start(account)["status"] == "started"
    manager.wait(10)
    return manager.status()


def test_tools_scan_all_accounts(manager: ScanManager, boxes: dict[str, FakeGmail]) -> None:
    boxes["one"].deliver(make_message("m1"))
    boxes["two"].deliver(make_message("m1"))  # same id in another mailbox
    started = server.trigger_scan()
    manager.wait(10)
    status = server.scan_status()
    json.dumps(status)
    assert status["running"] is None
    assert status["last_job"]["job_id"] == started["job_id"]
    assert status["last_job"]["status"] == "ok"
    assert status["last_job"]["extraction"] == {"unavailable": 2}
    assert status["unprocessed_invoices"] == 2
    assert status["configuration_problems"] == []
    assert [a["account"] for a in status["accounts"]] == ["one", "two"]
    for account in status["accounts"]:
        assert account["items_seen"] == 1
        assert account["last_run"]["status"] == "ok"
        assert account["last_run"]["trigger"] == "manual"
        assert account["last_run"]["invoices_added"] == 1


def test_single_account_and_unknown_account(
    manager: ScanManager, boxes: dict[str, FakeGmail]
) -> None:
    server.trigger_scan("ONE")
    manager.wait(10)
    assert boxes["one"].calls and not boxes["two"].calls
    with pytest.raises(ToolError, match="no enabled account"):
        server.trigger_scan("three")


def test_one_failing_account_does_not_stop_the_other(
    manager: ScanManager, boxes: dict[str, FakeGmail]
) -> None:
    boxes["one"].errors[("profile", None)] = 503
    boxes["two"].deliver(make_message("m1"))
    status = run(manager)
    assert status["last_job"]["status"] == "error"
    one, two = status["accounts"]
    assert "503" in one["last_run"]["error"] and one["last_successful_scan_at"] is None
    assert two["last_run"]["invoices_added"] == 1


def test_only_one_scan_at_a_time(boxes: dict[str, FakeGmail]) -> None:
    entered, release = threading.Event(), threading.Event()

    def slow(account: object, settings: object) -> FakeGmail:
        entered.set()
        assert release.wait(10)
        return boxes[account.name]  # type: ignore[attr-defined]

    manager = ScanManager(slow)
    first = manager.start()
    assert entered.wait(10)
    try:
        assert manager.start() == {"job_id": first["job_id"], "status": "already_running"}
        assert manager.status()["running"]["job_id"] == first["job_id"]
    finally:
        release.set()
    manager.wait(10)
    assert run(manager)["last_job"]["job_id"] != first["job_id"]


def test_extraction_runs_after_commit_and_retries(
    manager: ScanManager, boxes: dict[str, FakeGmail], monkeypatch: pytest.MonkeyPatch
) -> None:
    for message_id in ("a", "b", "c", "d"):
        boxes["one"].deliver(make_message(message_id))
    calls: list[int] = []

    def process(invoice_id: int) -> str:
        calls.append(invoice_id)
        with db.connection() as conn:  # own connection sees the committed row
            path = conn.execute(
                "SELECT pdf_path FROM invoices WHERE id = ?", (invoice_id,)
            ).fetchone()[0]
            assert Path(path).exists()
            if invoice_id == 1:
                conn.execute("UPDATE invoices SET extracted_json = '{}' WHERE id = 1")
                return "inserted"
            if invoice_id == 2:
                conn.execute(
                    "INSERT INTO pending (payload_json, status) "
                    "VALUES (?, 'open'), ('junk', 'open')",
                    (json.dumps({"invoice_id": 2}),),
                )
                return "pending"
        if invoice_id == 3:
            raise RuntimeError("boom")
        return "failed"

    install_extractor(monkeypatch, process)
    status = run(manager)
    assert calls == [1, 2, 3, 4]
    assert status["last_job"]["extraction"] == {"inserted": 1, "pending": 1, "failed": 2}

    calls.clear()
    assert run(manager)["unprocessed_invoices"] == 2
    assert calls == [3, 4]


def test_manual_invoices_are_not_extracted(
    manager: ScanManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    with db.connection() as conn:
        conn.execute("INSERT INTO invoices (source) VALUES ('manual')")
    calls: list[int] = []
    install_extractor(monkeypatch, lambda invoice_id: calls.append(invoice_id) or "inserted")
    assert run(manager)["last_job"]["extraction"] == {}
    assert calls == []


# --- configuration and cron -----------------------------------------------------


def test_files_missing_at_startup_and_added_later(env: Path) -> None:
    manager = ScanManager(lambda account, settings: FakeGmail(account.email))
    manager.start_scheduler()
    try:
        status = manager.status()
        assert "T03:15:00" in status["next_scheduled_scan"]
        assert len(status["configuration_problems"]) == 2
        assert run(manager)["last_job"]["status"] == "error"
        with pytest.raises(ToolError, match="accounts file not found"):
            server.trigger_scan()

        write_config(env)  # the Secret appears: no restart needed
        status = run(manager)
        assert status["last_job"]["status"] == "ok"
        assert status["configuration_problems"] == []
    finally:
        manager.stop_scheduler()


def test_missing_token_is_reported(boxes: dict[str, FakeGmail], env: Path) -> None:
    (env / "tokens.json").write_text(json.dumps({"accounts": {EMAILS["one"]: {}}}))
    assert ScanManager().status()["configuration_problems"] == ["no Gmail token for account 'two'"]


@pytest.mark.parametrize("name,value", [("SCAN_CRON", "nonsense"), ("SCAN_BACKFILL_DAYS", "x")])
def test_bad_settings_are_reported_not_raised(
    env: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    manager = ScanManager()
    manager.start_scheduler()
    status = manager.status()
    assert status["next_scheduled_scan"] is None
    assert name in status["configuration_problems"][0]


def test_cron_job_fires_a_scan(manager: ScanManager, monkeypatch: pytest.MonkeyPatch) -> None:
    fired = threading.Event()
    original = manager._run

    def observed(job: scheduler.ScanJob) -> None:
        original(job)
        fired.set()

    monkeypatch.setattr(manager, "_run", observed)
    manager.start_scheduler()
    try:
        assert manager._scheduler is not None
        manager._scheduler.modify_job(
            "nightly-scan", next_run_time=datetime.now(ZoneInfo("Europe/Berlin"))
        )
        assert fired.wait(10)
        assert manager.status()["accounts"][0]["last_run"]["trigger"] == "cron"
    finally:
        manager.stop_scheduler()


def test_restart_marks_interrupted_runs(env: Path) -> None:
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO scan_runs (job_id, mailbox, trigger, status, started_at) "
            "VALUES ('x', 'one@example.com', 'cron', 'running', '2026-01-01T00:00:00+00:00')"
        )
    manager = ScanManager()
    manager.start_scheduler()
    manager.stop_scheduler()
    assert manager.status()["accounts"][0]["last_run"]["status"] == "interrupted"


@pytest.mark.parametrize(
    "expression,weekdays",
    [
        ("0 3 * * 0", {6}),
        ("0 3 * * 7", {6}),
        ("0 3 * * 1-5", {0, 1, 2, 3, 4}),
        ("0 3 * * 0-2", {6, 0, 1}),
        ("0 3 * * mon,3", {0, 2}),
        ("0 3 * * */3", {6, 2, 5}),
    ],
)
def test_cron_weekdays_follow_crontab(expression: str, weekdays: set[int]) -> None:
    trigger = cron_trigger(expression)
    moment = datetime(2026, 1, 1, tzinfo=ZoneInfo("Europe/Berlin"))
    seen, previous = set(), None
    for _ in range(7):
        previous = trigger.get_next_fire_time(previous, previous or moment)
        seen.add(previous.weekday())
    assert seen == weekdays


@pytest.mark.parametrize("expression", ["", "* * *", "99 3 * * *", "0 3 * * 9", "0 3 * * 5-1"])
def test_invalid_cron(expression: str) -> None:
    with pytest.raises(ConfigError, match="SCAN_CRON"):
        cron_trigger(expression)


def test_each_step_of_old_mail_is_read_before_the_next(
    manager: ScanManager, boxes: dict[str, FakeGmail], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCAN_BACKFILL_DAYS", "90")
    monkeypatch.setenv("SCAN_BACKFILL_STEP_DAYS", "30")
    now_ms = int(time.time() * 1000)
    for age in (70, 40, 10):
        boxes["one"].deliver(make_message(f"age{age}", date_ms=now_ms - age * 86_400_000))
    seen: list[int] = []

    def process(invoice_id: int) -> str:
        with db.connection() as conn:
            seen.append(conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0])
        return "failed"

    install_extractor(monkeypatch, process)
    status = run(manager)
    assert seen == [1, 2, 3]  # one at a time, and a failed one is not tried again
    assert status["last_job"]["extraction"] == {"failed": 3}
    json.dumps(status)
