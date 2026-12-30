"""What the model must return, and the checks applied to it.

Two separate gates:

- :func:`parse_extraction` rejects output that does not match the schema.
- :func:`assess` checks matching output for plausibility. The model's own
  confidence can only lower the result, never outweigh a failed check.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from inventory_mcp.models import CATEGORIES, FOOD, MAX_QUANTITY
from inventory_mcp.store import alnum_key

AUTO_INSERT_CONFIDENCE = 0.8
"""Minimum confidence for inserting without a human."""

MAX_STRING = 500
MAX_LINES = 200
_CURRENCY_ALIASES = {"€": "EUR", "KČ": "CZK"}
_NULL_WORDS = {"", "-", "null", "none", "n/a", "unknown"}


class InvalidOutput(ValueError):
    """The model's reply does not match the schema."""


class _Strict(BaseModel):
    # No field has a default, so the generated JSON schema marks all of them as
    # required, which strict structured output needs. "Unknown" is null.
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


def _lower(value: Any) -> Any:
    return " ".join(value.split()).lower() if isinstance(value, str) else value


class Line(_Strict):
    kind: Literal["product", "shipping", "discount", "service", "other"]
    name: str
    brand: str | None
    model: str | None
    serial: str | None
    category: Annotated[str | None, BeforeValidator(_lower)]
    quantity: float | None
    line_total: float | None = Field(description="Price of the whole line including VAT")
    warranty_months: int | None


class Extraction(_Strict):
    document_type: Literal["invoice", "receipt", "credit_note", "order_confirmation", "other"]
    vendor: str | None
    invoice_no: str | None
    date: str | None = Field(description="Issue date, YYYY-MM-DD")
    total: float | None = Field(description="Amount payable including VAT")
    currency: str | None = Field(description="ISO 4217 code")
    items: list[Line]
    confidence: float = Field(ge=0, le=1)


def json_schema(categories: Iterable[str] = CATEGORIES) -> dict[str, Any]:
    """The schema for the model, which has to choose one of these categories."""
    schema = Extraction.model_json_schema()
    schema["$defs"]["Line"]["properties"]["category"] = {
        "anyOf": [{"enum": [*categories, FOOD], "type": "string"}, {"type": "null"}],
        "title": "Category",
    }
    return schema


JSON_SCHEMA = json_schema()


def parse_extraction(content: Any, categories: Iterable[str] = CATEGORIES) -> Extraction:
    """Parse the model's reply strictly; raise :class:`InvalidOutput` otherwise.

    A category off the list is dropped: it is not worth rejecting the whole reply for.

    Error text names fields and error types only, never the offending values.
    """
    if not isinstance(content, str):
        raise InvalidOutput("reply has no text content")
    try:
        data = Extraction.model_validate_json(content)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(str(part)[:40] for part in err['loc']) or 'reply'}: {err['type']}"
            for err in exc.errors(include_input=False, include_url=False)[:5]
        ]
        raise InvalidOutput("; ".join(problems)) from None
    if len(data.items) > MAX_LINES:
        raise InvalidOutput("items: too many")
    for part in (data, *data.items):
        for name, value in part:
            if isinstance(value, str) and len(value) > MAX_STRING:
                raise InvalidOutput(f"{name}: too long")
    known = {*categories, FOOD}
    for line in data.items:
        if line.category not in known:
            line.category = None
    return data


@dataclass
class Assessment:
    """Checked result: normalized fields, open questions, combined confidence."""

    invoice: dict[str, Any]
    items: list[dict[str, Any]]
    confidence: float
    issues: list[str] = field(default_factory=list)
    prepaid: bool = False
    """An invoice with nothing left to pay; its total is what the goods cost."""
    nothing_to_add: bool = False
    """Clearly not a purchase of goods, so nobody needs to look at it."""
    advance: bool = False
    """Only confirms an advance payment; the invoice for the goods is another document."""
    cost: float | None = None
    """For an invoice that asks for no money: what its lines cost together."""
    returned: list[dict[str, Any]] = field(default_factory=list)
    """Goods on a credit note: name, model, quantity and the (positive) price."""
    source_text: str | None = field(default=None, repr=False)

    @property
    def auto_insert(self) -> bool:
        return not self.issues and self.confidence >= AUTO_INSERT_CONFIDENCE


def _clean(value: str | None) -> str | None:
    """Collapse whitespace, drop control characters, map "n/a" and the like to None."""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value or "").split())
    return None if text.casefold() in _NULL_WORDS else text


def _invoice_date(value: str | None, today: date) -> tuple[str | None, str | None]:
    if value is None:
        return None, "date is missing"
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None, "date is not readable"
    if parsed > today + timedelta(days=1):
        return parsed.isoformat(), "date is in the future"
    if parsed.year < 2000:
        return parsed.isoformat(), "date is implausibly old"
    return parsed.isoformat(), None


def _amount_in_text(amount: float, text: str) -> bool:
    """Whether the amount's digits occur in the text, in any number format."""
    digits = re.sub(r"(?<=\d)[ \u00a0\u202f.,'](?=\d)", "", text)
    if f"{round(amount * 100):03d}" in digits:
        return True
    return float(amount).is_integer() and str(int(amount)) in digits


_CUSTOMER = re.compile(
    r"\bodb[eě]rate[lľ]\b|\bkupuj[uú]ci\b|\b(?:bill(?:ed)?|invoiced?|sold) to\b|\bcustomer\s*:|"
    r"\brechnungsempf[aä]nger\b|\bnabywca\b", re.IGNORECASE
)


def _for_someone_else(text: str, owners: Sequence[str]) -> bool:
    """The document has a place for the customer, and the user is nowhere on it."""
    names = [key for key in map(alnum_key, owners) if key]
    text = unicodedata.normalize("NFC", text)
    return bool(names and _CUSTOMER.search(text)) and not any(
        name in alnum_key(text) for name in names
    )


_PIECES = re.compile(r"\s*(\d{1,4})\s?(?:ks|kus\w*|pcs|pc|stk|stück|szt)\b", re.IGNORECASE)


def _day_first(value: str | None, text: str) -> str | None:
    """The date with day and month swapped back, if the document has only that one.

    With dots the day comes first: 6.5.2025 is 6 May.
    """
    match = re.fullmatch(r"(\d{4})-(\d\d)-(\d\d)", value or "")
    if not match:
        return value
    year, month, day = match.groups()

    def written(day: str, month: str) -> bool:
        return bool(re.search(rf"(?<!\d)0?{int(day)}\. ?0?{int(month)}\. ?{year}(?!\d)", text))

    if day != month and not written(day, month) and value not in text and written(month, day):
        return f"{year}-{day}-{month}"
    return value


def _pieces_in_text(name: str, text: str) -> int | None:
    """The number of pieces that stands right after the name, as in "Cap 60ks"."""
    name, text = " ".join(name.split()), " ".join(text.split())
    start = text.find(name) if name else -1
    while start >= 0:
        if match := _PIECES.match(text, start + len(name)):
            return int(match[1])
        start = text.find(name, start + 1)
    return None


def _tolerance(currency: str | None) -> float:
    """Allowed gap between lines and total: cash rounding plus cent rounding."""
    return 1.0 if currency in {"CZK", "HUF"} else 0.05


_DEPOSIT = re.compile(
    r"kauci|kaution|vratn\w* z[aá]loh|security deposit|refundable|"
    r"z[aá]loh\w*\b.*\bPET\b|\bPET\b.*\bz[aá]loh", re.IGNORECASE
)
_DONATION = re.compile(r"\bdonation\b|\bspende\b|\bfinančný dar\b", re.IGNORECASE)
_CARD_PAYMENT = re.compile(
    r"(?:card |visa |mastercard )?(?:platba|predaj|prodej|nákup|sale|purchase|payment|transaction|"
    r"zahlung|kartenzahlung|sprzedaż|płatność)(?: kartou| kartą)?",
    re.IGNORECASE,
)
_TERMINAL = re.compile(r"\bTID\b|\bAID\b|terminal|autoriz|authori[sz]ation|contactless", re.IGNORECASE)
_PAYS_INVOICE = re.compile(
    r"[úu]hrad\w* fakt[úu]r|platb\w* fakt[úu]r|payment (?:of|for) invoice|invoice payment", re.IGNORECASE
)


def _nothing_to_add(data: Extraction, source_text: str | None) -> bool:
    """Nothing the user would own: services, fees, food, deposits, card payment
    slips, terms and manuals. Goods, gift cards, unclear lines and a doubtful
    model still go to a human."""
    if data.confidence < AUTO_INSERT_CONFIDENCE:
        return False
    text = source_text or ""
    food = any(line.kind == "product" and line.category == FOOD for line in data.items)

    def harmless(line: Line) -> bool:
        if line.kind == "product":  # a free bag that comes with the coffee, too
            return line.category == FOOD or food and line.line_total == 0
        if line.kind != "other":
            return True
        name = _clean(line.name) or ""
        return bool(
            line.line_total is not None and abs(line.line_total) <= 0.05  # rounding
            or _DEPOSIT.search(name) or _DONATION.search(name)
            or data.document_type == "receipt" and _CARD_PAYMENT.fullmatch(name) and _TERMINAL.search(text)
        )

    if not all(harmless(line) for line in data.items):
        return False
    if data.document_type == "other":
        return True
    if not data.items:
        return data.document_type == "receipt" and bool(_PAYS_INVOICE.search(text))
    if any(line.kind in ("service", "product") or _DEPOSIT.search(line.name) for line in data.items):
        return True
    if any(line.kind == "other" and abs(line.line_total or 0) > 0.05 for line in data.items):
        return True
    # Only fees: make sure that no goods were missed.
    return data.document_type == "credit_note" or (
        bool(data.total) and None not in (costs := [line.line_total for line in data.items])
        and abs(sum(costs) - data.total) <= _tolerance(data.currency)
    )


def _returned(data: Extraction) -> list[dict[str, Any]]:
    if data.document_type != "credit_note":
        return []
    return [
        {
            "name": _clean(line.name), "model": _clean(line.model),
            "quantity": max(1, round(abs(line.quantity or 1))),
            "price": None if line.line_total is None else abs(line.line_total),
        }
        for line in data.items
        if line.kind == "product" and line.category != FOOD and line.line_total != 0
    ]


_INSTALMENTS = re.compile(r"spl[aá]tk|instal?lment|ratenzahlung|financing", re.IGNORECASE)
_ADVANCE = re.compile(
    r"z[aá]loh|preddav|prijat\w* platb|přijat\w* platb|advance|deposit|prepa(?:id|yment)|down ?payment",
    re.IGNORECASE,
)


def _paid_before(data: Extraction, source_text: str | None) -> Extraction:
    """An invoice with nothing left to pay, with what the goods cost as its total.

    Either only the amount payable is 0, or a line takes the advance off again.
    A discount of the whole price is no advance: such an invoice is left as it is.
    """
    if data.document_type != "invoice" or data.total != 0 or source_text is None:
        return data
    lines = [
        line for line in data.items
        if not ((line.line_total or 0) < 0 and _ADVANCE.search(line.name))
    ]
    if any(line.line_total is None for line in lines):
        return data
    cost = round(sum(line.line_total for line in lines), 2)
    if cost <= 0 or not _amount_in_text(cost, source_text):
        return data
    return data.model_copy(update={"items": lines, "total": cost})


def _apply_discounts(lines: list[Line]) -> dict[int, float] | None:
    """What was really paid per product line, by line index; None if unclear.

    Only for invoices whose lines add up to the total. A discount equal to the
    delivery cost cancels it. One listed straight after a product (or after
    another discount on it) lowers that product; others are spread over all
    products by price.
    """
    paid = {i: line.line_total for i, line in enumerate(lines) if line.kind == "product"}
    delivery = sum(line.line_total for line in lines if line.kind == "shipping")
    spread = 0.0
    target: int | None = None
    for i, line in enumerate(lines):
        if line.kind != "discount":
            target = i if line.kind == "product" else None
            continue
        amount = -line.line_total
        if amount < 0:
            return None
        if delivery > 0 and abs(amount - delivery) < 0.005:
            delivery = 0
        elif target is not None and amount <= paid[target]:
            paid[target] -= amount
        else:
            spread += amount
    whole = sum(paid.values())
    if spread > whole or any(price < 0 for price in paid.values()):
        return None
    left = spread
    for position, i in enumerate(paid, 1):
        # The last product takes the rounding difference.
        share = left if position == len(paid) else round(spread * paid[i] / whole, 2)
        left -= share
        paid[i] = round(paid[i] - share, 2)
    return paid if all(price >= 0 for price in paid.values()) else None


def assess(
    data: Extraction, *, source_text: str | None, truncated: bool = False,
    today: date | None = None, email: bool = False, owners: Sequence[str] = (),
) -> Assessment:
    """Check an extraction for plausibility.

    ``source_text`` is the PDF's text layer, or None when the model read page
    images; then its values cannot be compared with the document. ``email``: an
    order known only from an email always goes to a human. ``owners``: names the
    user has on invoices; one that names another customer goes to a human, too.
    """
    cost = None
    if data.document_type == "invoice" and data.total == 0:
        cost = round(sum(
            line.line_total or 0 for line in data.items
            if not ((line.line_total or 0) < 0 and _ADVANCE.search(line.name))
        ), 2)
    prepaid = data is not (data := _paid_before(data, source_text))
    issues: list[str] = []
    penalty = 0.0

    def fail(message: str, cost: float = 0.25) -> None:
        nonlocal penalty
        issues.append(message)
        penalty += cost

    if email:
        fail("only an order email, no invoice", 0.5)
    elif data.document_type not in ("invoice", "receipt"):
        fail(f"document is not an invoice ({data.document_type})", 0.5)
    if truncated:
        fail("document was too long to read completely")

    if source_text is not None and _for_someone_else(source_text, owners):
        fail("addressed to someone else")

    vendor, invoice_no = _clean(data.vendor), _clean(data.invoice_no)
    if not alnum_key(vendor):
        vendor = None
        fail("vendor is missing")
    if not alnum_key(invoice_no):
        invoice_no = None
        fail("invoice number is missing")
    elif source_text is not None and alnum_key(invoice_no) not in alnum_key(source_text):
        fail("invoice number does not appear in the document")

    issued, problem = _invoice_date(
        _day_first(_clean(data.date), source_text or ""), today or date.today()
    )
    if problem:
        fail(problem)

    currency = (_clean(data.currency) or "").upper()
    currency = _CURRENCY_ALIASES.get(currency, currency)
    if not re.fullmatch(r"[A-Z]{3}", currency):
        currency = None
        fail("currency is missing")

    total = data.total
    if total is None:
        fail("total is missing")
    elif total <= 0:
        fail("total is not positive")
        total = total if total == 0 else None
    elif source_text is not None and not _amount_in_text(total, source_text):
        fail("total does not appear in the document")

    unpriced = any(line.line_total is None for line in data.items)
    adds_up = (
        not unpriced
        and total is not None
        and abs(sum(line.line_total for line in data.items) - total) <= _tolerance(currency)
    )
    discounted = any(line.kind == "discount" for line in data.items)
    paid = _apply_discounts(data.items) if discounted and adds_up else None

    # With no goods on it, offer unclear lines (a gift card, say) for approval.
    wanted = "product"
    if not any(line.kind == "product" for line in data.items) and any(
        line.kind == "other" and (line.line_total or 0) > 0 for line in data.items
    ):
        wanted = "other"
        fail("not clear whether this belongs in the inventory", 0.3)

    items: list[dict[str, Any]] = []
    for index, line in enumerate(data.items):
        if line.kind == "product" and line.category == FOOD:
            continue
        if line.kind != wanted or (wanted == "other" and (line.line_total or 0) <= 0):
            continue
        item = {
            "name": _clean(line.name),
            "category": line.category,
            "brand": _clean(line.brand),
            "model": _clean(line.model),
            "serial": _clean(line.serial),
            "price": line.line_total if paid is None else paid.get(index, line.line_total),
        }
        if item["name"] is None:
            fail("an item has no name")
        if line.line_total is not None and line.line_total < 0:
            item["price"] = None
            fail("an item has a negative price")
        pieces = _pieces_in_text(line.name, source_text or "")
        if pieces and pieces != (line.quantity or 1):
            fail(f"an item may be {pieces} pieces, not {line.quantity or 1:g}", 0.1)
        if line.warranty_months is not None:
            if 1 <= line.warranty_months <= 240:
                item["warranty_months"] = line.warranty_months
            else:
                fail("an item has an implausible warranty")
        if line.quantity is not None and line.quantity != 1:
            if not 0 < line.quantity <= MAX_QUANTITY:
                fail("an item has an implausible quantity")
            elif line.quantity.is_integer():
                item["quantity"] = int(line.quantity)
            else:  # sold by length or weight
                item["notes"] = f"Quantity: {line.quantity:g}"
        items.append(item)
    if not items:
        fail("no purchased items found", 0.5)
    if unpriced:
        fail("a line has no price")
    elif data.items and total is not None and not adds_up:
        fail("lines do not add up to the total", 0.4)
    if any((li.line_total or 0) < 0 and _INSTALMENTS.search(li.name) for li in data.items):
        fail("part was paid in instalments; the prices may be too low")
    if discounted and paid is None:
        fail("invoice has a discount; item prices are before it", 0.1)

    # Page images: digits cannot be cross-checked, so cap the confidence.
    score = 1.0 - penalty - (0.1 if source_text is None else 0.0)
    return Assessment(
        invoice={
            "vendor": vendor, "invoice_no": invoice_no, "date": issued,
            "total": total, "currency": currency,
        },
        items=items,
        confidence=round(max(0.0, min(data.confidence, score)), 3),
        issues=list(dict.fromkeys(issues)),
        prepaid=prepaid,
        # Long terms and conditions are cut off, but have no lines at all.
        nothing_to_add=_nothing_to_add(data, source_text)
        and (not truncated or data.document_type == "other" and not data.items),
        advance=bool(data.items) and data.confidence >= AUTO_INSERT_CONFIDENCE
        and all(line.kind == "other" and _ADVANCE.search(line.name) for line in data.items),
        cost=cost,
        returned=[] if truncated or data.confidence < AUTO_INSERT_CONFIDENCE else _returned(data),
        source_text=source_text,
    )
