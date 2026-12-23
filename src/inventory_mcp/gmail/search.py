"""How order emails without a PDF are searched for in Gmail."""

ORDER_SEARCH = (
    "-filename:pdf -in:sent -category:promotions subject:{objednávka objednávky objednávku "
    "objednávke objednávce objednavka nákup faktúra faktura doklad order purchase invoice "
    "receipt bestellung rechnung zamówienie}"
)
"""Gmail's search has no word stems, so the forms are listed."""

CANCELLED_SEARCH = (
    "-filename:pdf -in:sent -category:promotions {stornovaná stornovali stornována storniert "
    "zrušená zrušili zrušena zrušeno cancelled canceled refunded refund}"
)
"""Emails that may say an order was cancelled; the subject is often only "Order status"."""
