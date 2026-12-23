"""Prices in one currency, at the rate of the day of the purchase.

The rates are the daily reference rates of the European Central Bank. Its whole
published history is downloaded, and only if a price needs a rate that is not
on file, so the request says nothing about what was bought or when.
"""

from __future__ import annotations

import csv
import io
import logging
import sqlite3
import threading
import zipfile
from bisect import bisect_right
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from typing import Any

import httpx

from inventory_mcp import db
from inventory_mcp.models import default_currency

logger = logging.getLogger(__name__)

URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"
MAX_AGE = 10
"""Days a rate stays usable: over weekends and holidays none is published."""
MAX_BYTES = 30_000_000


class Rates:
    """Converts prices to the default currency with the rates on file."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.base = default_currency()
        self._rates: dict[str, tuple[list[str], list[float]]] = {}
        for row in conn.execute("SELECT currency, day, per_euro FROM rates ORDER BY currency, day"):
            days, values = self._rates.setdefault(row["currency"], ([], []))
            days.append(row["day"])
            values.append(row["per_euro"])

    def _per_euro(self, currency: str, day: str) -> float | None:
        if currency == "EUR":
            return 1.0
        days, values = self._rates.get(currency, ([], []))
        at = bisect_right(days, day) - 1
        if at < 0 or days[at] < _earlier(day):
            return None
        return values[at]

    def convert(self, price: float | None, currency: str | None, day: str | None) -> float | None:
        """The price in the default currency, or None without a rate for the day."""
        if price is None or not currency:
            return None
        if currency == self.base:
            return price
        try:
            day = date.fromisoformat((day or "")[:10]).isoformat()
        except ValueError:
            return None
        own, base = self._per_euro(currency, day), self._per_euro(self.base, day)
        return round(price / own * base, 2) if own and base else None

    def add_values(self, rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """The rows with ``value`` and ``value_currency``: converted if possible, else as paid."""
        result = []
        for row in rows:
            value = self.convert(row["price"], row["currency"], _day(row))
            known = value is not None
            result.append({
                **row, "value": value if known else row["price"],
                "value_currency": self.base if known else row["currency"],
            })
        return result


def _day(row: Mapping[str, Any]) -> str | None:
    return row["purchase_date"] or row["created_at"]


def _earlier(day: str) -> str:
    return (date.fromisoformat(day) - timedelta(days=MAX_AGE)).isoformat()


def refresh() -> bool:
    """Download rates if a price needs one that is not on file; never raises."""
    try:
        with db.connection() as conn:
            rates = Rates(conn)
            rows = conn.execute(
                "SELECT price, currency, purchase_date, created_at FROM items "
                "WHERE price IS NOT NULL AND currency IS NOT NULL AND currency != ?", (rates.base,)
            ).fetchall()
            wanted = {
                row["currency"] for row in rows
                if rates.convert(row["price"], row["currency"], _day(row)) is None
            }
        if not wanted:
            return False
        wanted = (wanted | {rates.base}) - {"EUR"}
        found = _read(_download(), wanted)
        with db.connection() as conn:
            conn.executemany("INSERT OR REPLACE INTO rates (day, currency, per_euro) VALUES (?, ?, ?)", found)
        logger.info("exchange rates updated for %s", ", ".join(sorted(wanted)))
        return True
    except Exception as exc:  # sums are then shown per currency
        logger.warning("exchange rates could not be updated: %s", type(exc).__name__)
        return False


def refresh_in_background() -> None:
    threading.Thread(target=refresh, name="rates", daemon=True).start()


def _download() -> bytes:
    reply = httpx.get(URL, timeout=30, follow_redirects=True)
    reply.raise_for_status()
    return reply.content


def _read(data: bytes, wanted: set[str]) -> list[tuple[str, str, float]]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entry = archive.infolist()[0]
        if entry.file_size > MAX_BYTES:
            raise ValueError("file is too large")
        text = archive.read(entry).decode("utf-8-sig")
    found = []
    for row in csv.DictReader(io.StringIO(text), skipinitialspace=True):
        day = date.fromisoformat(row["Date"].strip()).isoformat()
        for currency in wanted:
            try:
                value = float(row.get(currency) or "")
            except ValueError:  # "N/A": not published that day
                continue
            if value > 0:
                found.append((day, currency, value))
    return found
