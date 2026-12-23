"""Mailbox to inventory through the real pipeline; only Gmail and the LLM are fake."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from inventory_mcp import server
from inventory_mcp.extract import pipeline
from inventory_mcp.scheduler import ScanManager
from extraction_helpers import INVOICE_LINES, FakeLLM, extraction, text_pdf
from fake_gmail import FakeGmail, make_message

NOW_MS = int(datetime.now(timezone.utc).timestamp() * 1000)


@pytest.fixture
def gmail(db_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGmail:
    accounts = tmp_path / "accounts.yaml"
    accounts.write_text("accounts:\n  - name: personal\n    email: me@example.com\n")
    monkeypatch.setenv("ACCOUNTS_FILE", str(accounts))
    return FakeGmail()


def scan(gmail: FakeGmail, llm: FakeLLM, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setattr(pipeline, "LLMClient", llm.client)
    manager = ScanManager(lambda account, settings: gmail)
    manager.start()
    manager.wait(30)
    job = manager.status()["last_job"]
    assert job["errors"] == []
    return job["extraction"]


def deliver(gmail: FakeGmail, message_id: str) -> None:
    pdf = text_pdf(*INVOICE_LINES)
    gmail.deliver(make_message(message_id, pdfs=(("invoice.pdf", pdf),), date_ms=NOW_MS))


def test_clear_invoice_becomes_items_once(gmail, monkeypatch) -> None:
    deliver(gmail, "m1")
    llm = FakeLLM(extraction())
    assert scan(gmail, llm, monkeypatch) == {"inserted": 1}
    [drill] = server.search_items("drill", limit=1)
    [invoice] = server.get_item(drill["id"])["invoices"]
    assert invoice["source"] == "email"
    assert Path(invoice["pdf_path"]).is_file()

    assert scan(gmail, llm, monkeypatch) == {}
    deliver(gmail, "m2")  # the shop mails the same invoice again
    assert scan(gmail, llm, monkeypatch) == {"duplicate": 1}
    assert server.spend_report()["count"] == 2


def test_outage_is_retried_by_the_next_scan(gmail, monkeypatch) -> None:
    deliver(gmail, "m1")
    assert scan(gmail, FakeLLM(503), monkeypatch) == {"failed": 1}
    assert scan(gmail, FakeLLM(extraction()), monkeypatch) == {"inserted": 1}


def test_rejected_invoice_is_not_queued_again(gmail, monkeypatch) -> None:
    deliver(gmail, "m1")
    llm = FakeLLM(extraction(confidence=0.3))
    assert scan(gmail, llm, monkeypatch) == {"pending": 1}
    [entry] = server.list_pending()
    server.resolve_pending(entry["id"], "reject")
    assert scan(gmail, llm, monkeypatch) == {}
    assert server.list_pending() == []
