"""Invoice heuristics on hand-made messages."""

from __future__ import annotations

import pytest
from fake_gmail import PDF, b64, make_message

from inventory_mcp.config import Account
from inventory_mcp.gmail.detect import is_invoice, parse_message


def detect(account: dict | None = None, **message: object) -> bool:
    raw = make_message("m1", **message)  # type: ignore[arg-type]
    return is_invoice(parse_message(raw), Account("a", "me@example.com", **(account or {})), ("store.example",))


NEUTRAL = {"subject": "Hello", "pdfs": (("document.pdf", PDF),)}


@pytest.mark.parametrize(
    "message",
    [
        {"subject": "Vaša FAKTÚRA č. 12"},
        {"subject": "Daňový doklad"},
        {"subject": "Potvrdenie objednávky"},
        {"subject": "Your invoice"},
        {**NEUTRAL, "body": "v prílohe posielame doklad o platbe"},
        {"subject": "Hello", "pdfs": (("faktura_2026.pdf", PDF),)},
        {**NEUTRAL, "sender": "Shop <info@mail.store.example>"},
    ],
)
def test_detected(message: dict) -> None:
    assert detect(**message)


@pytest.mark.parametrize(
    "message",
    [
        NEUTRAL,
        {"subject": "Invoice", "pdfs": ()},
        {"subject": "Invoice", "pdfs": (("photo.jpg", b"x"),)},
        {"labels": ("SPAM",)},
        {"labels": ("SENT",)},
        {**NEUTRAL, "sender": "x@notstore.example"},
        {**NEUTRAL, "sender": "x@store.example.evil.example"},
        {**NEUTRAL, "sender": '"info@store.example" <x@evil.example>'},
    ],
)
def test_not_detected(message: dict) -> None:
    assert not detect(**message)


def test_account_narrowing() -> None:
    assert detect({"keywords": ("Zmluvné",)}, **{**NEUTRAL, "subject": "zmluvne veci"})
    assert not detect({"exclude": ("NEWSLETTER",)}, sender="Newsletter <n@shop.example>")
    domains = {"from_domains": ("shop.example",)}
    assert detect(domains, **NEUTRAL)
    assert detect(domains, **{**NEUTRAL, "sender": "x@mail.shop.example"})
    assert not detect(domains, subject="Invoice", sender="x@other.example")


def test_nested_parts_and_html_body() -> None:
    raw = make_message("m1", subject="Fwd", pdfs=())
    html = "<p>va&scaron;a <b>fakt&uacute;ra</b></p>"
    raw["payload"]["parts"] = [
        {
            "partId": "0",
            "mimeType": "multipart/mixed",
            "parts": [
                {"partId": "0.0", "mimeType": "text/html", "body": {"data": b64(html.encode())}},
                {"partId": "0.1", "mimeType": "application/pdf", "body": {"data": b64(PDF)}},
            ],
        }
    ]
    message = parse_message(raw)
    assert "vaša" in message.body
    assert [(p.part_id, p.inline_data) for p in message.pdfs] == [("0.1", b64(PDF))]
    assert is_invoice(message, Account("a", "me@example.com"))
