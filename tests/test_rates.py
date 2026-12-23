"""One sum in one currency, at the rate of the day of the purchase."""

from __future__ import annotations

import io
import zipfile

import pytest

from inventory_mcp import db, rates, server
from inventory_mcp.web import queries

HISTORY = """Date,USD,CZK,PLN,
2026-06-08,1.10,24.0,4.0,
2026-06-05,1.10,25.0,4.2,
2026-06-04,1.10,N/A,4.3,
"""


@pytest.fixture
def ecb(monkeypatch) -> list:
    """The bank's file; the list counts the downloads."""
    calls = []

    def download() -> bytes:
        calls.append(1)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("eurofxref-hist.csv", HISTORY)
        return buffer.getvalue()

    monkeypatch.setattr(rates, "_download", download)
    return calls


def add(name: str, price: float, currency: str, day: str | None = "2026-06-07", **fields) -> dict:
    return server.add_item(name, price=price, currency=currency, purchase_date=day, **fields)


def test_one_sum_at_the_rate_of_the_day(db_file, ecb) -> None:
    add("Lamp", 10.0, "EUR", vendor="Alfa")
    add("Cone", 100.0, "CZK", vendor="Alfa")  # a Sunday: Friday's rate, 25
    add("Kit", 40.0, "PLN", "2026-06-08")
    assert server.spend_report()["totals"] == {"CZK": 100.0, "EUR": 10.0, "PLN": 40.0}  # no rates yet
    assert rates.refresh() is True and rates.refresh() is False and len(ecb) == 1
    report = server.spend_report()
    assert report["totals"] == {"EUR": 24.0} == server.inventory_overview()["spent"]
    assert next(g for g in report["by_vendor"] if g["vendor"] == "Alfa")["totals"] == {"EUR": 14.0}
    cone = next(item for item in report["items"] if item["name"] == "Cone")
    assert (cone["price"], cone["currency"], cone["value"], cone["value_currency"]) == (100.0, "CZK", 4.0, "EUR")
    with db.connection() as conn:
        rows = queries.items(conn)
        assert queries.totals(rows) == [(24.0, "EUR")]
        assert [row["name"] for row in queries.in_order(rows, "price")] == ["Kit", "Lamp", "Cone"]


def test_without_a_rate_the_price_stays_apart(db_file, ecb) -> None:
    add("Old", 100.0, "CZK", "2020-01-01")
    add("Odd", 5.0, "XXX")
    add("Lamp", 10.0, "EUR")
    rates.refresh()
    assert server.spend_report()["totals"] == {"CZK": 100.0, "EUR": 10.0, "XXX": 5.0}


def test_nothing_is_downloaded_for_euros_only(db_file, ecb) -> None:
    add("Lamp", 10.0, "EUR")
    assert rates.refresh() is False and ecb == []


def test_another_default_currency(db_file, ecb, monkeypatch) -> None:
    monkeypatch.setenv("DEFAULT_CURRENCY", "CZK")
    add("Lamp", 10.0, "EUR")
    add("Cable", 50.0, "CZK")
    add("Kit", 42.0, "PLN")
    rates.refresh()
    assert server.spend_report()["totals"] == {"CZK": 550.0}


@pytest.mark.parametrize("data", [b"not a zip", None])
def test_a_failed_download_changes_nothing(db_file, monkeypatch, data) -> None:
    add("Cone", 100.0, "CZK")
    monkeypatch.setattr(rates, "_download", lambda: data)
    assert rates.refresh() is False
    assert server.spend_report()["totals"] == {"CZK": 100.0}
