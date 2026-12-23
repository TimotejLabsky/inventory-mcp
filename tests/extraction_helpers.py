"""Synthetic invoices and a fake model endpoint."""

from __future__ import annotations

import io
import json
from typing import Any

import httpx
from PIL import Image

from inventory_mcp.extract.llm import LLMClient, LLMSettings

INVOICE_LINES = (
    "Example Shop s.r.o.", "Invoice F-2026/001", "Issued 03.11.2026",
    "Cordless drill  1 pc  89,99", "Drill bits  2 pcs  10,01", "Delivery 5,00",
    "Total 105,00 EUR",
)


def text_pdf(*lines: str) -> bytes:
    """A one-page PDF with a text layer."""
    body = "BT /F1 12 Tf 14 TL 50 800 Td " + " ".join(
        "({}) Tj T*".format(line.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)"))
        for line in lines
    ) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(body)} >>\nstream\n{body}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{obj}\nendobj\n".encode("latin-1")
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode()
    out += f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF".encode()
    return out


def image_pdf(pages: int = 1) -> bytes:
    """A PDF without a text layer, like a scan."""
    images = [Image.new("RGB", (300, 400), "white") for _ in range(pages)]
    buffer = io.BytesIO()
    images[0].save(buffer, format="PDF", save_all=True, append_images=images[1:])
    return buffer.getvalue()


def line(name: str = "Cordless drill", line_total: float | None = 89.99, **fields: Any) -> dict:
    return {
        "kind": "product", "name": name, "brand": None, "model": None, "serial": None,
        "category": None, "quantity": 1, "line_total": line_total, "warranty_months": None,
        **fields,
    }


def extraction(**fields: Any) -> dict:
    """What a good model returns for INVOICE_LINES."""
    return {
        "document_type": "invoice", "vendor": "Example Shop s.r.o.", "invoice_no": "F-2026/001",
        "date": "2026-11-03", "total": 105.0, "currency": "EUR",
        "items": [
            line(brand="Example", warranty_months=36),
            line("Drill bits", 10.01, quantity=2),
            line("Delivery", 5.0, kind="shipping"),
        ],
        "confidence": 0.95,
        **fields,
    }


class FakeLLM:
    """Answers with the queued replies in order, repeating the last one.

    A reply is a dict or string (message content), an int (HTTP status), an
    exception to raise, or an ``httpx.Response``.
    """

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def client(self) -> LLMClient:
        return LLMClient(
            LLMSettings(url="http://llm.test", model="test-model", api_key="test-key"),
            transport=httpx.MockTransport(self._handle),
            sleep=self.sleeps.append,
        )

    def body(self, index: int = -1) -> dict:
        return json.loads(self.requests[index].content)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        if isinstance(reply, int):
            return httpx.Response(reply, text="proxy error")
        content = json.dumps(reply) if isinstance(reply, dict) else reply
        return httpx.Response(200, json=completion(content))


def completion(content: Any, finish_reason: str = "stop") -> dict:
    return {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]}
