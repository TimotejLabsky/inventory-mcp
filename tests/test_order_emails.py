"""Orders that arrive as an email without a PDF."""

from __future__ import annotations

from pathlib import Path

import pytest

from fake_gmail import DAY_MS, JAN_2026_MS, FakeGmail, b64, make_message
from inventory_mcp import approvals, db
from inventory_mcp.config import Account, ConfigError, Settings, load_settings
from inventory_mcp.extract import pipeline
from inventory_mcp.extract.schema import Extraction
from inventory_mcp.gmail import fetch, orders
from inventory_mcp.gmail.detect import parse_message

ACCOUNT = Account("personal", "me@example.com")
BODY = "Thank you\nDesk lamp x 1\nTotal 24,90 €"


@pytest.fixture
def settings(db_file: Path) -> Settings:
    return load_settings({"INVENTORY_DB": str(db_file), "SCAN_BACKFILL_DAYS": "15000", "SCAN_BACKFILL_STEP_DAYS": "15000"})


def email(message_id: str = "m1", subject: str = "Order 10025001 confirmed", **more) -> dict:
    return make_message(message_id, subject=subject, pdfs=(), **{"body": BODY, **more})


def scan(gmail: FakeGmail, settings: Settings) -> fetch.ScanResult:
    return fetch.scan_account(ACCOUNT, settings, lambda *_: gmail)


def older(gmail: FakeGmail, settings: Settings) -> fetch.ScanResult | None:
    return fetch.scan_older(ACCOUNT, settings, lambda *_: gmail)


def rows(sql: str) -> list[dict]:
    with db.connection() as conn:
        return [dict(row) for row in conn.execute(sql)]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (email(), True),
        (email(subject="Vaša objednávka č. 10025001 bola prijatá"), True),
        (email(subject="Zamówienie 10025001"), True),
        (email(body="Desk lamp x 1"), False),  # no price
        (email(subject="Hello"), False),
        (email(subject="Extra 20% off your next order"), False),
        (email(subject="Ohodnoťte svoj nákup"), False),
        (email(subject="Order 10025001: how did it go?"), False),
        (email(subject="Re: Order 10025001"), False),
        (email(subject="Order 10025001 cancelled"), False),
        (email(labels=("CATEGORY_PROMOTIONS",)), False),
        (email(labels=("SPAM",)), False),
        (email(labels=("SENT", "INBOX")), False),
        (make_message("m1", subject="Order 10025001", body=BODY), False),  # has a PDF
    ],
)
def test_is_order(message: dict, expected: bool) -> None:
    assert orders.is_order(parse_message(message), ACCOUNT) is expected


def test_account_rules_apply() -> None:
    message = parse_message(email())
    assert not orders.is_order(message, Account("a", "a@example.com", exclude=("shop.example",)))
    assert not orders.is_order(message, Account("a", "a@example.com", from_domains=("b.example",)))
    assert orders.is_order(message, Account("a", "a@example.com", from_domains=("shop.example",)))


def test_order_key() -> None:
    def key(subject: str, sender: str = "a@shop.example", body: str = BODY, i: str = "m1") -> str:
        return orders.order_key(parse_message(email(i, subject, sender=sender, body=body)))

    assert key("Order 10025001 confirmed") == key("Your order AB10025001", "x@mail.shop.example")
    assert key("Order 10025001 confirmed") != key("Order 10025001 confirmed", "a@other.example")
    assert key("Thank you", body="Order number: 10025001\n5 €") == key("Order 10025001 confirmed")
    assert key("Paid: order 10025001 of 05-01-2026") == key("Order 10025001 confirmed")
    assert key("Order (20481-2025)") != key("Order (20481-2026)")
    # A date or a year is not an order number.
    assert key("Order of 5. 1. 2026", i="m1") != key("Order of 5. 2. 2026", i="m2")
    assert key("Order 2026-01-05", i="m1") != key("Order 2026-01-05", i="m2")
    assert key("Your order", i="m1") != key("Your order", i="m2")  # no number: never merged


def test_readable_drops_what_a_reader_does_not_see() -> None:
    html = (
        "<head><title>t</title></head><style>.a{width:5 €}</style><p>Desk&nbsp;lamp\u200b</p>"
        "<table><tr><td>1 pc</td><td>24,90&euro;</td></tr></table><script>alert(1)</script>"
    )
    assert orders.readable(html) == "Desk lamp\n1 pc  24,90€"


def test_html_part_is_preferred() -> None:
    message = email(body="View this in a browser")
    message["payload"]["parts"].append(
        {"partId": "9", "mimeType": "text/html", "filename": "", "body": {"data": b64(b"<p>Lamp $5</p>")}}
    )
    assert orders.body_text(parse_message(message)) == "Lamp $5"


def test_one_document_per_order(settings: Settings) -> None:
    gmail = FakeGmail()
    gmail.deliver(email("a", date_ms=JAN_2026_MS))
    gmail.deliver(email("b", "Order 10025001 shipped", date_ms=JAN_2026_MS + DAY_MS))
    gmail.deliver(email("c", "Order 10025002 confirmed", date_ms=JAN_2026_MS + 2 * DAY_MS))
    result = scan(gmail, settings)
    assert (result.mode, result.invoices_added, result.error) == ("backfill", 2, None)
    first = Path(rows("SELECT pdf_path FROM invoices ORDER BY id")[0]["pdf_path"])
    assert first.suffix == ".txt"
    text = first.read_text()
    assert "Subject: Order 10025001 confirmed\nReceived: 2026-01-05\n" in text and "Desk lamp" in text

    gmail.deliver(email("d", "Order 10025001 delivered"))
    gmail.deliver(email("e", "Order 10025003 confirmed"))
    assert scan(gmail, settings).invoices_added == 1
    with db.connection() as conn:
        conn.execute("DELETE FROM scan_state")
    assert scan(gmail, settings).invoices_added == 0


def test_mailbox_scanned_before_is_searched_once_more(settings: Settings) -> None:
    gmail = FakeGmail()
    gmail.deliver(email())
    scan(gmail, settings)
    with db.connection() as conn:
        conn.executescript(
            "DELETE FROM gmail_attachments; DELETE FROM invoices; UPDATE scan_state SET orders_days = 0"
        )
    assert (scan(gmail, settings).mode, older(gmail, settings).invoices_added) == ("incremental", 1)
    assert older(gmail, settings) is None


def test_can_be_switched_off(db_file: Path) -> None:
    env = {"INVENTORY_DB": str(db_file), "SCAN_BACKFILL_DAYS": "15000", "SCAN_BACKFILL_STEP_DAYS": "15000", "SCAN_ORDER_EMAILS": "false"}
    gmail = FakeGmail()
    gmail.deliver(email())
    assert scan(gmail, load_settings(env)).invoices_added == 0
    assert rows("SELECT orders_days FROM scan_state") == [{"orders_days": 0}]
    with pytest.raises(ConfigError, match="SCAN_ORDER_EMAILS"):
        load_settings({**env, "SCAN_ORDER_EMAILS": "maybe"})


class Model:
    def __init__(self, **changes) -> None:
        self.changes, self.calls = changes, []

    def extract(self, **kwargs) -> Extraction:
        self.calls.append(kwargs)
        line = {
            "kind": "product", "name": "Desk lamp", "brand": None, "model": None, "serial": None,
            "category": "furniture", "quantity": 1.0, "line_total": 24.9, "warranty_months": None,
        }
        return Extraction.model_validate({
            "document_type": "order_confirmation", "vendor": "Shop", "invoice_no": "10025001",
            "date": "2026-01-05", "total": 24.9, "currency": "EUR",
            "items": [{**line, **self.changes.pop("line", {})}], "confidence": 1.0, **self.changes,
        })


@pytest.mark.parametrize("kind", ["order_confirmation", "receipt"])
def test_order_email_always_asks(settings: Settings, kind: str) -> None:
    gmail, model = FakeGmail(), Model(document_type=kind)
    gmail.deliver(email())
    scan(gmail, settings)
    assert pipeline.process_invoice(1, client=model) == "pending"
    assert model.calls[0]["email"] is True and "Desk lamp" in model.calls[0]["text"]
    assert rows("SELECT reason FROM pending") == [{"reason": "only an order email, no invoice"}]


def test_food_in_an_order_email_asks_nothing(settings: Settings) -> None:
    gmail = FakeGmail()
    gmail.deliver(email())
    scan(gmail, settings)
    model = Model(line={"category": "food and drink"})
    assert pipeline.process_invoice(1, client=model) == "nothing"


def test_fuller_email_replaces_a_poor_one_until_read(settings: Settings) -> None:
    gmail = FakeGmail()
    gmail.deliver(email("a", "Order 10025001 shipped", body="Total 24,90 €"))
    gmail.deliver(email("b", body="Lamp 20,00 €\nDelivery 4,90 €\nTotal 24,90 €", date_ms=JAN_2026_MS + DAY_MS))
    assert scan(gmail, settings).invoices_added == 1
    [row] = rows("SELECT pdf_path FROM invoices")
    assert "Lamp" in Path(row["pdf_path"]).read_text()
    # Still waiting for an answer: read again.
    assert pipeline.process_invoice(1, client=Model()) == "pending"
    gmail.deliver(email("c", body="5 € 5 € 5 € 5 € 5 € 5 €"))
    assert scan(gmail, settings).invoices_added == 0
    [row] = rows("SELECT pdf_path, extracted_json FROM invoices")
    assert "5 € 5 €" in Path(row["pdf_path"]).read_text() and row["extracted_json"] is None
    assert rows("SELECT id FROM pending") == []
    # Decided: left alone, whatever comes.
    pipeline.process_invoice(1, client=Model())
    with db.connection() as conn:
        approvals.resolve(conn, 1, "reject")
    [before] = rows("SELECT * FROM invoices")
    gmail.deliver(email("d", body="5 € " * 20))
    assert scan(gmail, settings).invoices_added == 0
    assert rows("SELECT * FROM invoices") == [before]


def test_order_found_after_a_later_email_said_nothing(settings: Settings) -> None:
    gmail = FakeGmail()
    gmail.deliver(email("a", "Order 10025001 closed", body="Total 24,90 €"))
    scan(gmail, settings)
    assert pipeline.process_invoice(1, client=Model(document_type="other", items=[])) == "nothing"
    gmail.deliver(email("b", body="Lamp 20,00 €\nDelivery 4,90 €\nTotal 24,90 €"))
    scan(gmail, settings)
    assert pipeline.process_invoice(1, client=Model()) == "pending"


def test_email_about_several_orders_does_not_replace_one() -> None:
    old = "Order 10025001\nTotal 5 €"
    assert orders.fuller("Order 10025001\nLamp 5 €\nTotal 5 €", old, "shop.example:10025001")
    assert not orders.fuller(
        "Order 10025001\n5 €\nOrder 10025002\n7 €", old, "shop.example:10025001"
    )


def add(kind: str, path: Path, **changes) -> str:
    """File one document read as ``changes``; ``kind`` is "email" or "pdf"."""
    with db.connection() as conn:
        invoice_id = conn.execute(
            "INSERT INTO invoices (source, pdf_path, created_at) VALUES ('email', ?, '2026-01-05')",
            (str(path / f"x.{'txt' if kind == 'email' else 'pdf'}"),),
        ).lastrowid
        read = Model(document_type="order_confirmation" if kind == "email" else "invoice", **changes).extract()
        document = pipeline.Document(
            f"{read.vendor} {read.invoice_no} 24.90", [], False, email=kind == "email"
        )
        return pipeline._file_result(conn, invoice_id, read, pipeline._assess(read, document))


COMPANY = {"vendor": "Light Trading Ltd", "invoice_no": "F-778899", "date": "2026-01-07"}


def test_order_is_settled_by_its_invoice_under_another_name(db_file: Path, tmp_path: Path) -> None:
    db.migrate(db_file)
    assert add("pdf", tmp_path, **COMPANY) == "inserted"
    assert add("email", tmp_path) == "duplicate"
    # Ordered again: one invoice settles one order only.
    assert add("email", tmp_path, invoice_no="10025002") == "pending"


@pytest.mark.parametrize("changes", [
    {"total": 25.9}, {"date": "2026-04-01"}, {"line": {"name": "Garden hose"}}, {"currency": "CZK"},
])
def test_other_purchases_still_ask(db_file: Path, tmp_path: Path, changes: dict) -> None:
    db.migrate(db_file)
    add("pdf", tmp_path, **COMPANY)
    assert add("email", tmp_path, **changes) == "pending"


def test_invoice_after_an_approved_order_is_shown_with_its_items(db_file: Path, tmp_path: Path) -> None:
    db.migrate(db_file)
    assert add("email", tmp_path) == "pending"
    with db.connection() as conn:
        approvals.resolve(conn, 1, "approve")
    assert add("pdf", tmp_path, **COMPANY) == "duplicate"
    assert len(rows("SELECT id FROM items")) == 1
    assert rows("SELECT invoice_id FROM invoice_items ORDER BY 1") == [{"invoice_id": 1}, {"invoice_id": 2}]


@pytest.mark.parametrize("name", ["Záloh Martin PET", "Donation to a@example.com"])
def test_deposit_or_donation_asks_nothing(db_file: Path, tmp_path: Path, name: str) -> None:
    db.migrate(db_file)
    assert add("email", tmp_path, line={"kind": "other", "name": name}) == "nothing"


def test_same_order_placed_twice_asks_even_after_the_first_was_approved(
    db_file: Path, tmp_path: Path
) -> None:
    db.migrate(db_file)
    add("email", tmp_path)
    with db.connection() as conn:
        approvals.resolve(conn, 1, "approve")
    assert add("email", tmp_path, invoice_no="10025002") == "pending"
    assert "possible duplicate" in rows("SELECT reason FROM pending WHERE id = 2")[0]["reason"]
    pipeline.settle_pending()
    assert rows("SELECT status FROM pending WHERE id = 2") == [{"status": "open"}]


def test_instalments_are_not_a_discount(db_file: Path, tmp_path: Path) -> None:
    db.migrate(db_file)
    line = Model().extract().items[0].model_dump()
    items = [
        {**line, "name": "Dishwasher", "line_total": 400.0},
        {**line, "kind": "discount", "name": "Pevné splátky", "line_total": -375.1},
    ]
    assert add("pdf", tmp_path, items=items) == "pending"
    assert "instalments" in rows("SELECT reason FROM pending")[0]["reason"]


@pytest.mark.parametrize("name", ["Firm_10_2022_Výplatná_páska_Novak.pdf", "Payslip 2022-10.pdf", "Vplatn_pska_10_2022.pdf"])
def test_payslips_are_left_alone(settings: Settings, name: str) -> None:
    gmail = FakeGmail()
    gmail.deliver(make_message("p", subject="Invoice", pdfs=((name, b"%PDF-1.5 x"),)))
    assert scan(gmail, settings).invoices_added == 0
