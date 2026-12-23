"""Finding items the same way for the tools and the web pages."""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from typing import Any

FIELDS = (
    "name", "brand", "model", "serial", "vendor", "category", "location", "notes", "ref", "tags",
    "given_to",
)


def plain(text: Any) -> str:
    """Lower case without accents, so that "stol" finds "stôl"."""
    decomposed = unicodedata.normalize("NFKD", str(text or "").casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def words(query: str | None) -> list[str]:
    return plain(query).split()


def has_words(row: Mapping[str, Any], wanted: list[str]) -> bool:
    """Whether every word occurs somewhere in the item, in any order."""
    text = "\n".join(plain(row[field]) for field in FIELDS)
    return all(word in text for word in wanted)
