"""Which things the user probably no longer has, going by their age.

Only a suggestion: nothing changes until the user says what became of them. How long
things last is set per category; some kinds of things last less than their category.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any, NamedTuple

from inventory_mcp import categories, search

ASK_AGAIN_YEARS = 2
"""How long "I still have it" holds."""


class Kind(NamedTuple):
    words: re.Pattern[str]
    """Looked for in the name without accents, in lower case."""
    years: int
    reason: str


KINDS = (
    Kind(re.compile(
        r"screen protector|protective film|tempered glass|panzerglas|schutz(?:folie|glas|hulle)|"
        r"ochrann\w* (?:foli|skl)|tvrden\w* skl|handyhulle|"
        r"\b(?:case|cover|bumper|puzdro|pouzdro|kryt|obal)\b.*"
        r"\b(?:iphone|ipad|galaxy|huawei|honor|xiaomi|redmi|nokia|pixel|oneplus|lg|watch|mobil|telefon|phone|airpods)\b|"
        r"\b(?:iphone|ipad|galaxy|huawei|honor|xiaomi|redmi|nokia|pixel|oneplus|phone)\b.*"
        r"\b(?:case|cover|bumper|puzdro|pouzdro|kryt|obal)\b"
    ), 3, "cases and screen protectors usually go with the phone, watch or tablet"),
    Kind(re.compile(r"\bli-?po\b|\blipol\b|\bli-?ion\b|\d ?mah\b|\bakumulator"), 5,
         "rechargeable batteries wear out"),
    Kind(re.compile(
        r"\bfilament|\b(?:pla|petg)\b|alkali|button cell|knopfzelle|gombikov\w* bateri|knoflikov\w* bateri|"
        r"zinkov\w* bateri|parfum|parfem|perfume|toaletn\w* vod|eau de|nahradn\w* (?:hlavic|cepel|britv)|"
        r"razor blade|rasierklingen|lubricant|toner|cartridge|atrament\w* (?:napln|kazet)"
    ), 2, "gets used up"),
)


class Doubt(NamedTuple):
    reason: str
    score: float
    """Age in expected lifetimes; 1 and more means probably gone."""


def _years_since(day: str | None, today: date) -> float | None:
    try:
        return (today - date.fromisoformat(day or "")).days / 365.25
    except ValueError:
        return None


def find(
    conn: sqlite3.Connection, items: Iterable[Mapping[str, Any]], today: date | None = None
) -> dict[int, Doubt]:
    """The doubtful ones among ``items``, by item id."""
    today = today or date.today()
    lasting = {c["name"]: c["years"] for c in categories.listing(conn)}
    result: dict[int, Doubt] = {}
    for item in items:
        age, kept = _years_since(item["purchase_date"], today), _years_since(item["kept_on"], today)
        if item["status"] != "active" or age is None or kept is not None and kept < ASK_AGAIN_YEARS:
            continue
        category = categories.clean(item["category"]) or categories.OTHER
        years = lasting.get(category, categories.DEFAULT_YEARS)
        if years is None:
            continue
        reason = f"{category}: usually kept for about {years} years"
        name = search.plain(item["name"])
        for kind in KINDS:
            if kind.years < years and kind.words.search(name):
                years, reason = kind.years, kind.reason
        if age >= years:
            result[item["id"]] = Doubt(reason, age / years)
    return result
