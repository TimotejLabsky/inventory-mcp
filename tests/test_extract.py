"""LLM client, schema validation and plausibility checks."""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
from extraction_helpers import INVOICE_LINES, FakeLLM, completion, extraction, image_pdf, line, text_pdf

from inventory_mcp.extract import pipeline
from inventory_mcp.extract.llm import LLMSettings, LLMUnavailable
from inventory_mcp.extract.schema import JSON_SCHEMA, InvalidOutput, assess, parse_extraction

TEXT = "\n".join(INVOICE_LINES)
TODAY = date(2026, 12, 1)


def check(source_text: str | None = TEXT, truncated: bool = False, **fields):
    data = parse_extraction(json.dumps(extraction(**fields)))
    return assess(data, source_text=source_text, truncated=truncated, today=TODAY)


# --- client ---------------------------------------------------------------------


def test_settings_from_env() -> None:
    assert LLMSettings.from_env({}).problem == "LLM_URL is not set"
    assert LLMSettings.from_env({"LLM_URL": "http://x"}).problem == "LLM_MODEL is not set"
    for names in (
        ("LLM_URL", "LLM_MODEL", "LLM_API_KEY"),
        ("LITELLM_URL", "EXTRACTION_MODEL", "LITELLM_API_KEY"),
    ):
        settings = LLMSettings.from_env(dict(zip(names, ("http://x", "m", "secret\n"))))
        assert (settings.url, settings.model, settings.api_key) == ("http://x", "m", "secret")
        assert settings.problem is None and "secret" not in repr(settings)


def test_request_uses_strict_schema() -> None:
    llm = FakeLLM(extraction())
    assert llm.client().extract(text="hello").vendor == "Example Shop s.r.o."
    [request] = llm.requests
    assert str(request.url) == "http://llm.test/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer test-key"
    body = llm.body()
    assert body["model"] == "test-model"
    assert body["response_format"]["json_schema"] == {
        "name": "invoice", "strict": True, "schema": JSON_SCHEMA,
    }
    for part in (JSON_SCHEMA, JSON_SCHEMA["$defs"]["Line"]):
        assert part["additionalProperties"] is False
        assert set(part["required"]) == set(part["properties"])


@pytest.mark.parametrize(
    "failure", [500, 503, 429, 408, httpx.ConnectError("x"), httpx.ReadTimeout("x")]
)
def test_transient_failure_is_retried_with_backoff(failure) -> None:
    llm = FakeLLM(failure, failure, extraction())
    llm.client().extract(text="hello")
    assert len(llm.requests) == 3
    assert llm.sleeps[1] > llm.sleeps[0] > 0


@pytest.mark.parametrize("failure", [502, httpx.ConnectError("x"), httpx.Response(200, text="<html>")])
def test_gives_up_after_three_attempts(failure) -> None:
    llm = FakeLLM(failure)
    with pytest.raises(LLMUnavailable):
        llm.client().extract(text="hello")
    assert len(llm.requests) == 3


@pytest.mark.parametrize("status", [400, 401, 404, 422, 302])
def test_other_statuses_are_not_retried(status: int) -> None:
    llm = FakeLLM(status)
    with pytest.raises(LLMUnavailable, match=str(status)):
        llm.client().extract(text="hello")
    assert len(llm.requests) == 1


def test_invalid_output_is_retried() -> None:
    llm = FakeLLM("not json", extraction())
    llm.client().extract(text="hello")
    assert len(llm.requests) == 2
    assert "rejected" in llm.body()["messages"][-1]["content"]


@pytest.mark.parametrize(
    "reply",
    ["{}", httpx.Response(200, json=completion(None)),
     httpx.Response(200, json=completion(json.dumps(extraction()), "length"))],
)
def test_persistently_invalid_output(reply) -> None:
    llm = FakeLLM(reply)
    with pytest.raises(InvalidOutput):
        llm.client().extract(text="hello")
    assert len(llm.requests) == 3


def refused_reply() -> httpx.Response:
    """A server that checks replies itself, behind a proxy, refusing one."""
    detail = "Error code: 422 - {'error': 'invalid_response_format_output', 'message': 'SECRET'}"
    return httpx.Response(422, json={"error": {"message": detail}})


def test_reply_refused_by_the_server_is_corrected() -> None:
    llm = FakeLLM(refused_reply(), extraction())
    llm.client().extract(text="hello")
    assert len(llm.requests) == 2 and llm.sleeps == []
    assert "rejected" in llm.body()["messages"][-1]["content"]


def test_reply_refused_every_time_is_invalid_output(caplog) -> None:
    llm = FakeLLM(refused_reply())
    with pytest.raises(InvalidOutput):
        llm.client().extract(text="hello")
    assert len(llm.requests) == 3
    assert "SECRET" not in caplog.text


# --- schema ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"extra": 1}, {"total": "105"}, {"total": True}, {"total": float("nan")},
        {"confidence": 95}, {"items": None}, {"document_type": "bill"},
        {"vendor": "x" * 501}, {"items": [{"name": "Drill"}]}, {"items": [line()] * 201},
    ],
)
def test_malformed_output_is_rejected(change: dict) -> None:
    with pytest.raises(InvalidOutput):
        parse_extraction(json.dumps(extraction(**change)))


def test_missing_key_is_rejected_and_values_stay_out_of_the_error() -> None:
    data = extraction(total="private value")
    del data["vendor"]
    with pytest.raises(InvalidOutput, match="vendor") as error:
        parse_extraction(json.dumps(data))
    assert "private value" not in str(error.value)


# --- checks ---------------------------------------------------------------------


def test_good_extraction_passes() -> None:
    result = check()
    assert result.issues == []
    assert result.auto_insert
    assert result.confidence == 0.95
    assert [item["name"] for item in result.items] == ["Cordless drill", "Drill bits"]
    assert result.items[1]["quantity"] == 2


@pytest.mark.parametrize(
    ("change", "issue"),
    [
        ({"vendor": None}, "vendor is missing"),
        ({"vendor": "N/A"}, "vendor is missing"),
        ({"invoice_no": " "}, "invoice number is missing"),
        ({"invoice_no": "F-999"}, "invoice number does not appear"),
        ({"date": None}, "date is missing"),
        ({"date": "03.11.2026"}, "date is not readable"),
        ({"date": "2027-11-03"}, "date is in the future"),
        ({"total": None}, "total is missing"),
        ({"total": -105.0}, "total is not positive"),
        ({"total": 777.77}, "total does not appear"),
        ({"total": 89.99}, "lines do not add up"),
        ({"currency": "euros"}, "currency is missing"),
        ({"document_type": "credit_note"}, "not an invoice"),
        ({"items": []}, "no purchased items"),
        ({"items": [line(line_total=None)]}, "a line has no price"),
        ({"items": [line(line_total=-1)]}, "negative price"),
        ({"items": [line(name="")]}, "no name"),
        ({"items": [line(warranty_months=0)]}, "implausible warranty"),
        ({"items": [line(line_total=112.0), line("Voucher", -5.0, kind="discount")]}, "discount"),
        ({"items": [line("Gift card", 105.0, kind="other")]}, "not clear whether"),
    ],
)
def test_failed_check_outweighs_a_confident_model(change: dict, issue: str) -> None:
    result = check(**{"confidence": 1.0, **change})
    assert any(issue in found for found in result.issues)
    assert not result.auto_insert
    assert result.confidence < 1.0


def test_model_doubt_blocks_auto_insert() -> None:
    result = check(confidence=0.5)
    assert result.issues == [] and not result.auto_insert


def test_truncated_document_blocks_auto_insert() -> None:
    assert not check(truncated=True).auto_insert


def test_vision_result_has_capped_confidence() -> None:
    result = check(source_text=None, confidence=1.0)
    assert result.confidence == 0.9 and result.auto_insert


@pytest.mark.parametrize("shown", ["1 234,50", "1.234,50", "1,234.50", "1\u00a0234,50", "1234.50"])
def test_total_is_found_in_any_number_format(shown: str) -> None:
    result = check(f"F-2026/001 total {shown}", total=1234.5, items=[line(line_total=1234.5)])
    assert result.issues == []


# --- PDF reading ----------------------------------------------------------------


def test_text_layer_is_used() -> None:
    document = pipeline.read_pdf(text_pdf(*INVOICE_LINES))
    assert "F-2026/001" in document.text and document.images == []


def test_scan_is_rendered_to_images() -> None:
    document = pipeline.read_pdf(image_pdf())
    assert document.text is None and not document.truncated
    assert document.images[0].startswith(b"\x89PNG")


def test_long_documents_are_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    long_scan = pipeline.read_pdf(image_pdf(pipeline.MAX_IMAGE_PAGES + 1))
    assert len(long_scan.images) == pipeline.MAX_IMAGE_PAGES and long_scan.truncated
    monkeypatch.setattr(pipeline, "MAX_TEXT_CHARS", 50)
    long_text = pipeline.read_pdf(text_pdf(*INVOICE_LINES))
    assert len(long_text.text) == 50 and long_text.truncated


@pytest.mark.parametrize("data", [b"", b"not a pdf", b"%PDF-1.4\ngarbage"])
def test_unreadable_pdf(data: bytes) -> None:
    with pytest.raises(pipeline.UnreadablePdf):
        pipeline.read_pdf(data)


def test_category_comes_from_the_list_and_quantity_is_a_field() -> None:
    from inventory_mcp.extract.schema import JSON_SCHEMA, Line, assess, parse_extraction

    assert "tools" in json.dumps(JSON_SCHEMA["$defs"]["Line"]["properties"]["category"])
    base = {"kind": "product", "name": "X", "brand": None, "model": None, "serial": None,
            "line_total": 1.0, "warranty_months": None}
    assert Line(**base, category=" Tools ", quantity=1).category == "tools"
    made_up = extraction(items=[{**base, "category": "gizmos", "quantity": 1}])
    assert parse_extraction(json.dumps(made_up)).items[0].category is None
    assert parse_extraction(json.dumps(made_up), ["gizmos"]).items[0].category == "gizmos"

    def item(quantity: float) -> tuple[dict, list[str]]:
        reply = {"document_type": "invoice", "vendor": "V", "invoice_no": "1", "date": "2026-01-01",
                 "total": 1.0, "currency": "EUR", "confidence": 1.0,
                 "items": [{**base, "category": "tools", "quantity": quantity}]}
        result = assess(parse_extraction(json.dumps(reply)), source_text=None)
        return result.items[0], result.issues

    assert item(3)[0]["quantity"] == 3
    assert item(2.5)[0]["notes"] == "Quantity: 2.5" and "quantity" not in item(2.5)[0]
    assert "an item has an implausible quantity" in item(1e300)[1]


@pytest.mark.parametrize(
    ("lines", "total", "prices"),
    [
        # Straight after the product, and free delivery shown as a discount.
        ([("product", 200.0), ("discount", -50.0), ("product", 8.0), ("shipping", 2.5),
          ("discount", -2.5)], 158.0, [150.0, 8.0]),
        # A coupon at the end is spread by price, to the cent.
        ([("product", 20.0), ("product", 10.0), ("shipping", 3.0), ("discount", -10.0)], 23.0,
         [13.33, 6.67]),
        ([("product", 20.0), ("discount", -20.0), ("product", 5.0)], 5.0, [0.0, 5.0]),
    ],
)
def test_discounts_are_taken_off_the_price(lines, total, prices) -> None:
    from inventory_mcp.extract.schema import assess, parse_extraction

    items = [line(f"L{i}", amount, kind=kind) for i, (kind, amount) in enumerate(lines)]
    result = assess(
        parse_extraction(json.dumps(extraction(items=items, total=total))), source_text=None
    )
    assert [item["price"] for item in result.items] == prices
    assert result.issues == [] and result.auto_insert


@pytest.mark.parametrize(
    ("lines", "total"),
    [
        ([("product", 50.0), ("discount", -3.0)], 50.0),  # does not add up
        ([("product", 50.0), ("discount", 3.0)], 53.0),  # a discount that adds
        ([("product", 5.0), ("service", 10.0), ("discount", -9.0)], 6.0),  # more than the goods
    ],
)
def test_unclear_discounts_go_to_a_human(lines, total) -> None:
    from inventory_mcp.extract.schema import assess, parse_extraction

    items = [line(f"L{i}", amount, kind=kind) for i, (kind, amount) in enumerate(lines)]
    result = assess(
        parse_extraction(json.dumps(extraction(items=items, total=total))), source_text=None
    )
    assert "invoice has a discount; item prices are before it" in result.issues


@pytest.mark.parametrize(
    "read, text, expected",
    [
        ("2026-06-05", "Paid 6.5.2026 20:15", "2026-05-06"),
        ("2026-06-05", "Datum 06. 05. 2026", "2026-05-06"),
        ("2026-05-06", "Paid 6.5.2026", "2026-05-06"),
        ("2026-06-05", "Issued 5.6.2026, due 6.5.2026", "2026-06-05"),  # both are there
        ("2026-06-05", "2026-06-05, due 6.5.2026", "2026-06-05"),
        ("2026-06-05", "Paid 6/5/2026", "2026-06-05"),  # may be American
        ("2026-06-05", "Paid 16.5.2026", "2026-06-05"),
    ],
)
def test_swapped_day_and_month_are_put_right(read: str, text: str, expected: str) -> None:
    assert check(f"{TEXT}\n{text}", date=read).invoice["date"] == expected


def test_prompt_tells_serials_from_product_codes() -> None:
    from inventory_mcp.extract.llm import SYSTEM_PROMPT

    assert "product code" in SYSTEM_PROMPT and "S/N" in SYSTEM_PROMPT
