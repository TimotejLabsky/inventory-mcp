"""Message parsing and invoice heuristics.

The rules favour recall: a false positive costs one extraction and is caught
by the pending queue, while a miss is silent. Only messages carrying a PDF
qualify here; :mod:`inventory_mcp.gmail.orders` looks at the others.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Any

from inventory_mcp.config import Account
from inventory_mcp.gmail.client import GmailError, decode_base64url

# Compared after normalize(): lower case, no diacritics, substring match.
# Stems cover Slovak and Czech inflection (faktúra, faktúry, faktúru…).
DEFAULT_KEYWORDS: tuple[str, ...] = (
    "faktur",
    "danovy doklad",
    "doklad o platbe",
    "doklad o zaplateni",
    "doklad o kupe",
    "uctenk",
    "objednavk",
    "invoice",
    "receipt",
    "rechnung",
    "facture",
    "factura",
    "fattura",
    "confirmation",
)

SHOP_DOMAINS: tuple[str, ...] = (
    "amazon.com", "amazon.co.uk", "amazon.de", "amazon.fr", "amazon.es", "amazon.it",
    "ebay.com", "aliexpress.com", "ikea.com",
)
"""Shops whose PDFs are taken even without a keyword; ``SHOP_DOMAINS`` adds others."""

SKIPPED_LABELS = {"SPAM", "TRASH", "DRAFT", "CHAT"}
MAX_BODY_CHARS = 200_000
# Some senders drop accented letters from file names: "Vplatn_pska".
_PAYSLIP = re.compile(r"vy?platn\w*[\s_-]*pa?sk|pay[\s_-]?slip|(?:lohn|gehalts)abrechnung")


@dataclass(frozen=True)
class PdfPart:
    """A PDF attachment; ``filename`` is untrusted sender input."""

    part_id: str
    filename: str
    attachment_id: str | None
    inline_data: str | None


@dataclass(frozen=True)
class Message:
    id: str
    sender: str
    subject: str
    body: str
    labels: frozenset[str]
    internal_date_ms: int | None
    pdfs: tuple[PdfPart, ...]
    html: str = ""
    plain: str = ""

    @property
    def sender_domain(self) -> str:
        return parseaddr(self.sender)[1].rpartition("@")[2].lower()


def normalize(text: str) -> str:
    """Lower-case, strip diacritics and collapse whitespace."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return " ".join("".join(c for c in decomposed if not unicodedata.combining(c)).split())


def _walk(part: dict[str, Any]) -> Iterator[dict[str, Any]]:
    stack = [part]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.get("parts") or []))


def _source(part: dict[str, Any]) -> str:
    try:
        raw = decode_base64url((part.get("body") or {}).get("data") or "")
    except GmailError:
        return ""  # an unreadable text part must not hide the attachments
    return raw.decode("utf-8", errors="replace")


def parse_message(raw: dict[str, Any]) -> Message:
    """Reduce a ``format=full`` Gmail message to what detection needs."""
    payload = raw.get("payload") or {}
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers") or []}
    texts: list[str] = []
    sources: dict[str, list[str]] = {"text/html": [], "text/plain": []}
    pdfs: list[PdfPart] = []
    for part in _walk(payload):
        filename = part.get("filename") or ""
        mime = (part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        if mime in ("application/pdf", "application/x-pdf") or filename.lower().endswith(".pdf"):
            if _PAYSLIP.search(normalize(filename)):
                continue  # private, and never a purchase
            pdfs.append(
                PdfPart(
                    part_id=str(part.get("partId") or "0"),
                    filename=filename,
                    attachment_id=body.get("attachmentId"),
                    inline_data=body.get("data"),
                )
            )
        elif mime in ("text/plain", "text/html") and not filename:
            source = _source(part)
            sources[mime].append(source)
            text = source[:MAX_BODY_CHARS]
            texts.append(
                html.unescape(re.sub(r"<[^<>]*>", " ", text)) if mime == "text/html" else text
            )
    try:
        internal_date_ms = int(raw["internalDate"])
    except (KeyError, TypeError, ValueError):
        internal_date_ms = None
    return Message(
        id=raw["id"],
        sender=headers.get("from", ""),
        subject=headers.get("subject", ""),
        body="\n".join(texts),
        labels=frozenset(raw.get("labelIds") or []),
        internal_date_ms=internal_date_ms,
        pdfs=tuple(pdfs),
        html="\n".join(sources["text/html"]),
        plain="\n".join(sources["text/plain"]),
    )


def in_domains(domain: str, domains: tuple[str, ...]) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in domains)


def is_invoice(message: Message, account: Account, shops: tuple[str, ...] = ()) -> bool:
    """Whether the message's PDFs should be archived for this account."""
    if not message.pdfs or message.labels & SKIPPED_LABELS:
        return False
    if "SENT" in message.labels and "INBOX" not in message.labels:
        return False  # own outgoing mail; mail to oneself carries both labels

    header_text = normalize(f"{message.sender} {message.subject}")
    if any(normalize(pattern) in header_text for pattern in account.exclude):
        return False
    if account.from_domains:
        # Listing a sender is itself the signal, like a known shop.
        return in_domains(message.sender_domain, account.from_domains)
    if in_domains(message.sender_domain, (*SHOP_DOMAINS, *shops)):
        return True

    filenames = " ".join(pdf.filename for pdf in message.pdfs)
    text = normalize(f"{message.subject} {filenames} {message.body}")
    keywords = (*DEFAULT_KEYWORDS, *(normalize(k) for k in account.keywords))
    return any(keyword in text for keyword in keywords)
