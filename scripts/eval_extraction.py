#!/usr/bin/env python3
"""Score invoice extraction on local samples.

For every NAME.pdf in the sample directory there must be a NAME.json with the
expected values, for example:

    {"vendor": "Example Shop", "invoice_no": "2026001", "date": "2026-11-03",
     "total": 92.98, "currency": "EUR",
     "items": [{"name": "Drill", "price": 89.99}]}

Only the keys present are scored. A null value means "the document does not say".
"items" is one field: it is correct when the prices of all products match
(names are free text and are not compared).

Reads LLM_URL, LLM_MODEL and LLM_API_KEY. Does not use the
database. Exit status: 0 accuracy reached, 1 below the threshold, 2 bad input.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from inventory_mcp.extract.llm import LLMClient, LLMUnavailable
from inventory_mcp.extract.pipeline import UnreadablePdf, extract_document
from inventory_mcp.extract.schema import Assessment, InvalidOutput
from inventory_mcp.store import alnum_key, vendor_key

FIELDS = ("vendor", "invoice_no", "date", "total", "currency", "items")


def matches(field: str, expected: Any, actual: Any) -> bool:
    if field == "items":
        want = sorted(_cents(item["price"]) for item in expected or [])
        return want == sorted(_cents(item["price"]) for item in actual or [])
    if expected is None or actual is None:
        return expected is actual
    if field == "vendor":
        return vendor_key(expected) == vendor_key(actual)
    if field == "invoice_no":
        return alnum_key(expected) == alnum_key(actual)
    if field == "total":
        return _cents(expected) == _cents(actual)
    return expected == actual


def _cents(value: float | None) -> int:
    return -1 if value is None else round(value * 100)


def load_samples(directory: Path) -> list[tuple[Path, dict[str, Any]]]:
    """PDFs with their expected values; raises ValueError on a bad sample."""
    samples = []
    for pdf in sorted(directory.glob("*.pdf")):
        try:
            expected = json.loads(pdf.with_suffix(".json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"{pdf.name}: no readable expected JSON ({exc})") from exc
        if not isinstance(expected, dict) or not expected or set(expected) - set(FIELDS):
            raise ValueError(f"{pdf.name}: expected JSON must have keys from {', '.join(FIELDS)}")
        samples.append((pdf, expected))
    if not samples:
        raise ValueError(f"no PDFs in {directory}")
    return samples


def main(argv: list[str] | None = None, client: LLMClient | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("samples", type=Path, nargs="?", default=Path("samples"))
    parser.add_argument("--threshold", type=float, default=0.8, help="default: 0.8")
    args = parser.parse_args(argv)
    try:
        samples = load_samples(args.samples)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = client or LLMClient()
    correct = dict.fromkeys(FIELDS, 0)
    scored = dict.fromkeys(FIELDS, 0)
    for pdf, expected in samples:
        result: Assessment | None = None
        note = ""
        try:
            _, result = extract_document(pdf, client)
            note = "auto-insert" if result.auto_insert else f"pending: {'; '.join(result.issues)}"
        except (LLMUnavailable, InvalidOutput, UnreadablePdf) as exc:
            note = f"no result: {type(exc).__name__}: {exc}"
        # A failed extraction gets every field wrong, including expected nulls.
        actual = {**result.invoice, "items": result.items} if result else {}
        wrong = []
        for field, value in expected.items():
            scored[field] += 1
            if result and matches(field, value, actual[field]):
                correct[field] += 1
            else:
                wrong.append(field)
        confidence = f"{result.confidence:.2f}" if result else "-"
        print(
            f"{pdf.name}: {len(expected) - len(wrong)}/{len(expected)}"
            f"  confidence {confidence}  {note}"
        )
        for field in wrong:
            print(f"    {field}: expected {expected[field]!r}, got {actual.get(field)!r}")

    print()
    for field in FIELDS:
        if scored[field]:
            print(f"{field:<11}{correct[field]}/{scored[field]}")
    accuracy = sum(correct.values()) / sum(scored.values())
    print(f"{'overall':<11}{accuracy:.1%} (threshold {args.threshold:.0%})")
    return 0 if accuracy >= args.threshold else 1


if __name__ == "__main__":
    sys.exit(main())
