"""Order emails without a PDF: which ones count, and the text kept from them.

A shop sends several emails about one order. The first one that lists a price
is kept, under the shop's domain and the order number, and the rest are skipped.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from html.parser import HTMLParser

from inventory_mcp.config import Account, local_timezone
from inventory_mcp.gmail.detect import SKIPPED_LABELS, Message, in_domains, normalize

MAX_CHARS = 40_000

# Compared with normalize()d subjects.
_SUBJECT = re.compile(
    r"objednav|\bnakup\b|faktur|\bdoklad|\border\b|\bpurchase\b|\binvoice\b|\breceipt\b|"
    r"bestell|rechnung|zamowieni"
)
_NOT_AN_ORDER = re.compile(
    r"\b(?:re|fw|fwd):|zlav|slev|\d ?% ?(?:off|zlav|slev)|recenz|ohodno|\breview\b|how did it go|zadarmo|zdarma|"
    r"pre-order|odmen|reward|nedokoncen|finish your order|odmietnut|declined|oneskoren|zpozden|"
    r"delayed|vraten|zrusen|stornovan|cancell?ed|refund"
)
_CURRENCY = r"(?:€|\$|£|\beur\b|\bczk\b|\busd\b|\bgbp\b|\bpln\b|kč|zł)"
_PRICE = re.compile(rf"{_CURRENCY}\s?\d|\d\s?{_CURRENCY}", re.IGNORECASE)
_NUMBER = re.compile(r"(?<![A-Z0-9])(?=[A-Z0-9-]*\d{4})[A-Z0-9][A-Z0-9-]{3,}(?![a-z])")
_DATE = re.compile(r"\b\d{1,2}[./-] ?\d{1,2}[./-] ?\d{2,4}\b|\b\d{4}-\d\d-\d\d\b|(?<![\w-])(?:19|20)\d\d\b(?!-)")
_NUMBER_IN_TEXT = re.compile(
    r"(?:objedn\w*|order|bestell\w*)[^\n\d]{0,30}\n?\s*#?\s*([A-Z]{0,4}[-#]?\d[\dA-Z-]{3,})",
    re.IGNORECASE,
)


class _Text(HTMLParser):
    """The words of an HTML email, with line breaks where a reader sees them."""

    HIDDEN = {"style", "script", "head", "title", "template"}
    BLOCKS = {"p", "div", "tr", "br", "li", "h1", "h2", "h3", "h4", "table", "ul", "ol"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in self.HIDDEN:
            self.hidden += 1
        elif tag in self.BLOCKS:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append("  ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in self.BLOCKS:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.out.append(re.sub(r"\s+", " ", data))


def readable(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    parser.close()
    # Invisible characters pad the preview line of many shop emails.
    text = re.sub(r"[\u00a0\u00ad\u034f\u2007\u200b-\u200f\ufeff]+", " ", "".join(parser.out))
    lines = (re.sub(r" {2,}", "  ", line).strip() for line in text.split("\n"))
    return "\n".join(line for line in lines if line)


def body_text(message: Message) -> str:
    return (readable(message.html) or message.plain.strip())[:MAX_CHARS]


def is_order(message: Message, account: Account) -> bool:
    """Whether an email without a PDF tells what was ordered and for how much."""
    if message.pdfs or message.labels & {*SKIPPED_LABELS, "SENT", "CATEGORY_PROMOTIONS"}:
        return False
    header = normalize(f"{message.sender} {message.subject}")
    if any(normalize(pattern) in header for pattern in account.exclude):
        return False
    if account.from_domains and not in_domains(message.sender_domain, account.from_domains):
        return False
    subject = normalize(message.subject)
    return bool(
        _SUBJECT.search(subject)
        and not _NOT_AN_ORDER.search(subject)
        and _PRICE.search(body_text(message))
    )


_CANCELLED_SUBJECT = re.compile(r"\b(?:zrusen|stornovan)[aeyo]\b|\bcancell?ed\b|^refund for\b|\bstorniert\b")
_CANCELLED = re.compile(
    r"\b(?:bol[aoi]?|byl[aoiy]?)\b[^.!?]{0,60}\b(?:zrusen|stornovan)[aeyoi]?\b"
    r"|\bj?sme (?:\w+ ){0,3}(?:zrusili|stornovali)\b|\b(?:zrusili|stornovali) j?sme\b"
    r"|\bstav\w*\b.{0,120}?\b(?:zrusen|stornovan)[aeyo]\b"
    r"|\bwurden?\b[^.!?]{0,60}\b(?:storniert|erstattet)\b"
    r"|\b(?:has|have|was|were|is|are)(?: been)? (?:\w+ ){0,2}(?:cancell?ed|refunded)\b"
    r"|\bwe(?: have|'ve)? (?:\w+ ){0,2}(?:cancell?ed|refunded)\b"
    r"|\b(?:issued|arranged|processed|sent you|you have) (?:\w+ ){0,3}refund\b"
    r"|\brefund (?:has been|was|is) (?:issued|processed|sent|completed)\b"
)
_ONLY_IF = re.compile(
    r"\b(?:ak|pokial|pokud|jestli\w*|keby|kdyby|aby|v pripade|if|when|once|unless|until|should|wenn|falls)\b"
)


def is_cancellation(message: Message, account: Account) -> bool:
    """Whether an email says that something was cancelled or refunded, not that it could be."""
    if message.pdfs or message.labels & {*SKIPPED_LABELS, "SENT", "CATEGORY_PROMOTIONS"}:
        return False
    subject, text = normalize(message.subject), normalize(body_text(message))
    header = f"{normalize(message.sender)} {subject}"
    if account.email in header or any(normalize(pattern) in header for pattern in account.exclude):
        return False
    if account.from_domains and not in_domains(message.sender_domain, account.from_domains):
        return False
    if not _SUBJECT.search(f"{subject} {text}"):
        return False  # a flight, a meeting, a subscription
    if _CANCELLED_SUBJECT.search(subject):
        return True
    return any(
        not _ONLY_IF.search(re.split(r"[.!?] ", text[max(0, found.start() - 80):found.end()])[-1])
        for found in _CANCELLED.finditer(text)
    )


def fuller(new: str, old: str, key: str) -> bool:
    """Whether another email about the order tells more; the first may only say "shipped".

    One about a parcel with several orders does not count: it lists them all.
    """
    number = key.rpartition(":")[2]
    others = {n for n in re.findall(r"\d{8,}", new) if len(n) == len(number)} - {number}
    return not others and len(_PRICE.findall(new)) > len(_PRICE.findall(old))


def order_key(message: Message) -> str:
    """The same for all emails about one order; unique if no number is found."""
    numbers = _NUMBER.findall(_DATE.sub(" ", message.subject))
    if numbers:
        number = max(numbers, key=len)
    else:
        found = _NUMBER_IN_TEXT.search(_DATE.sub(" ", body_text(message)))
        number = found.group(1) if found else ""
    digits = re.sub(r"^\D+", "", number)  # "DV123456" in one email, "123456" in the next
    # Shops mail from several hosts, such as tracking.shop.example.
    shop = ".".join(message.sender_domain.split(".")[-2:])
    return f"{shop}:{digits}" if digits else f"message:{message.id}"


def received(message: Message) -> str:
    """The day the email came."""
    moment = (
        datetime.now(timezone.utc)
        if message.internal_date_ms is None
        else datetime.fromtimestamp(message.internal_date_ms / 1000, timezone.utc)
    )
    return f"{moment.astimezone(local_timezone()):%Y-%m-%d}"


def document(message: Message) -> bytes:
    """What is archived and read: the email as plain text."""
    head = f"From: {message.sender}\nSubject: {message.subject}\nReceived: {received(message)}\n\n"
    return (head + body_text(message)).encode()
