"""Emails that say an order was cancelled or refunded."""

from __future__ import annotations

from pathlib import Path

import pytest

from fake_gmail import DAY_MS, JAN_2026_MS, FakeGmail
from inventory_mcp import approvals, cancellations, db, server
from inventory_mcp.config import Account, Settings
from inventory_mcp.extract import pipeline
from inventory_mcp.gmail import orders
from inventory_mcp.gmail.detect import parse_message
from test_order_emails import ACCOUNT, Model, email, rows, scan, settings  # noqa: F401

LATER = JAN_2026_MS + 3 * DAY_MS


def cancelled(message_id: str = "c1", subject: str = "Order status", **more) -> dict:
    return email(message_id, subject, **{"body": "Your order 10025001 has been cancelled.", "date_ms": LATER, **more})


def ordered(gmail: FakeGmail, settings: Settings, *, add: bool = True, **changes) -> None:  # noqa: F811
    gmail.deliver(email())
    scan(gmail, settings)
    pipeline.process_invoice(1, client=Model(**changes))
    if add:
        with db.connection() as conn:
            approvals.resolve(conn, 1, "approve")


@pytest.mark.parametrize(("subject", "body", "expected"), [
    ("Objednávka č. 10025001 bola zrušená", "", True),
    ("Stav objednávky", "Vaša objednávka č. 101 bola v zmysle podmienok stornovaná.", True),
    ("Zmena stavu", "Nový stav objednávky: Zrušená", True),
    ("Re: objednávka", "Vašu objednávku sme stornovali.", True),
    ("Objednávka", "Vaši objednávku jsme zrušili", True),
    ("Your order", "The shop sent you a partial refund of 5 USD.", True),
    ("Your membership was cancelled", "Goodbye", False),
    ("Your order", "We have refunded 5 USD for order 10025001.", True),
    ("Bestellung", "Ihre Bestellung 10025001 wurde leider storniert.", True),
    ("Order confirmed", "Here is a link to cancel the order. Refunds take 14 days.", False),
    ("Potvrdenie objednávky", "Odkaz na zrušenie objednávky", False),
    ("Order confirmed", "If your order was cancelled, write to us.", False),
    ("Objednávka prijatá", "Ak bola objednávka zrušená, peniaze vrátime.", False),
])
def test_is_cancellation(subject: str, body: str, expected: bool) -> None:
    message = parse_message(cancelled(subject=subject, body=body))
    assert orders.is_cancellation(message, ACCOUNT) is expected


@pytest.mark.parametrize("more", [
    {"labels": ("SENT",)}, {"labels": ("SPAM",)}, {"labels": ("CATEGORY_PROMOTIONS",)},
    {"sender": "Me <me@example.com>"},
])
def test_own_mail_and_adverts_say_nothing(more: dict) -> None:
    assert not orders.is_cancellation(parse_message(cancelled(**more)), ACCOUNT)


def test_account_rules_apply() -> None:
    message = parse_message(cancelled())
    assert not orders.is_cancellation(message, Account("a", "a@example.com", exclude=("shop.example",)))
    assert not orders.is_cancellation(message, Account("a", "a@example.com", from_domains=("b.example",)))


def test_cancelled_order_in_the_inventory_is_asked_once(settings: Settings) -> None:  # noqa: F811
    gmail = FakeGmail()
    ordered(gmail, settings)
    gmail.deliver(cancelled())
    gmail.deliver(cancelled("c2", "Refund for order 10025001", date_ms=LATER + DAY_MS))
    assert scan(gmail, settings).invoices_added == 0
    assert (cancellations.check(), cancellations.check()) == (1, 0)
    assert rows("SELECT status FROM items") == [{"status": "active"}]  # only a question
    [entry] = server.list_pending()
    assert (entry["kind"], entry["reason"]) == ("return", cancellations.REASON)
    assert entry["payload"]["cancelled_items"] == [1]
    assert [item["id"] for item in entry["may_be_returned"]] == [1]
    pipeline.settle_pending()
    assert len(server.list_pending()) == 1

    [item] = server.resolve_return(entry["id"], [1])["items"]
    assert item["status"] == "returned"
    assert item["notes"].endswith("order 10025001 cancelled or refunded by the shop")
    gmail.deliver(cancelled("c3", date_ms=LATER + 2 * DAY_MS))
    scan(gmail, settings)
    assert cancellations.check() == 0 and server.list_pending() == []


def test_things_that_came_after_all_stay(settings: Settings) -> None:  # noqa: F811
    gmail = FakeGmail()
    ordered(gmail, settings)
    gmail.deliver(cancelled())
    scan(gmail, settings)
    cancellations.check()
    server.resolve_pending(server.list_pending()[0]["id"], "reject")
    gmail.deliver(cancelled("c2"))
    scan(gmail, settings)
    assert cancellations.check() == 0 and server.list_pending() == []
    assert rows("SELECT status FROM items") == [{"status": "active"}]


def test_order_that_still_waits_says_so(settings: Settings) -> None:  # noqa: F811
    gmail = FakeGmail()
    ordered(gmail, settings, add=False)
    gmail.deliver(cancelled())
    scan(gmail, settings)
    assert (cancellations.check(), cancellations.check()) == (1, 0)
    [entry] = server.list_pending()
    assert entry["reason"] == f"{cancellations.REASON}; only an order email, no invoice"
    server.resolve_pending(entry["id"], "approve")  # the user knows better
    assert cancellations.check() == 0 and server.list_pending() == []


def test_cancellation_read_before_its_order(settings: Settings) -> None:  # noqa: F811
    gmail = FakeGmail()
    gmail.deliver(cancelled())
    scan(gmail, settings)
    assert cancellations.check() == 0
    ordered(gmail, settings, add=False)
    assert cancellations.check() == 1


@pytest.mark.parametrize(("body", "more", "changes"), [
    ("Your order 10025009 has been cancelled.", {}, {}),
    ("Your order 10025001 has been cancelled.", {"date_ms": JAN_2026_MS - 5 * DAY_MS}, {}),  # before it
    ("Your order 100250 has been cancelled.", {"sender": "a@other.example"}, {"invoice_no": "100250"}),
    ("Your order was cancelled. Call 101", {}, {"invoice_no": "101"}),  # not an order number
])
def test_other_orders_are_left_alone(
    settings: Settings, body: str, more: dict, changes: dict  # noqa: F811
) -> None:
    gmail = FakeGmail()
    ordered(gmail, settings, **changes)
    gmail.deliver(cancelled(body=body, **more))
    scan(gmail, settings)
    assert cancellations.check() == 0 and server.list_pending() == []


def test_short_number_counts_for_the_same_shop(settings: Settings) -> None:  # noqa: F811
    gmail = FakeGmail()
    ordered(gmail, settings, invoice_no="101")
    gmail.deliver(cancelled(body="Objednávka č. 101 bola stornovaná."))
    scan(gmail, settings)
    assert cancellations.check() == 1


def test_goods_that_came_with_another_order(settings: Settings) -> None:  # noqa: F811
    """Ordered twice, one of them cancelled; the invoice belongs to the other."""
    gmail = FakeGmail()
    ordered(gmail, settings)
    gmail.deliver(email("m2", "Order 10025002 confirmed"))
    gmail.deliver(email("m3", "Order 10025003 confirmed"))
    gmail.deliver(cancelled(body="Your order 10025002 has been cancelled."))
    scan(gmail, settings)
    for invoice_id, number in ((2, "10025002"), (3, "10025003")):
        pipeline.process_invoice(invoice_id, client=Model(invoice_no=number))
    with db.connection() as conn:
        approvals.resolve_group(conn, [], [2, 3])  # the same purchase
    assert cancellations.check() == 0
    gmail.deliver(cancelled("c2", body="Your order 10025003 has been cancelled."))
    scan(gmail, settings)
    assert cancellations.check() == 1  # none is left


def test_missing_text_does_not_stop_the_others(settings: Settings) -> None:  # noqa: F811
    gmail = FakeGmail()
    ordered(gmail, settings)
    gmail.deliver(cancelled("c1", date_ms=LATER - DAY_MS))
    gmail.deliver(cancelled("c2"))
    scan(gmail, settings)
    Path(rows("SELECT text_path FROM cancellations ORDER BY date")[0]["text_path"]).unlink()
    assert cancellations.check() == 1


def test_older_mail_is_searched_for_them(settings: Settings) -> None:  # noqa: F811
    gmail = FakeGmail()
    gmail.deliver(cancelled())
    assert scan(gmail, settings).mode == "backfill"
    assert len(rows("SELECT id FROM cancellations")) == 1
