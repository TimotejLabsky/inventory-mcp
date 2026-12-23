"""In-memory stand-in for the googleapiclient Gmail service (no network)."""

from __future__ import annotations

import base64
import re
from types import SimpleNamespace
from typing import Any

import httplib2
from googleapiclient.errors import HttpError

PDF = b"%PDF-1.4 fake invoice"
DAY_MS = 86_400_000
JAN_2026_MS = 1_767_600_000_000  # 2026-01-05


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def make_message(
    message_id: str,
    subject: str = "Faktúra 1",
    sender: str = "Shop <billing@shop.example>",
    body: str = "Hello",
    pdfs: tuple[tuple[str, bytes], ...] = (("invoice.pdf", PDF),),
    labels: tuple[str, ...] = ("INBOX",),
    date_ms: int = JAN_2026_MS,
) -> dict[str, Any]:
    """A ``format=full`` message; attachment bytes go under the ``_data`` key."""
    parts: list[dict[str, Any]] = [
        {
            "partId": "0",
            "mimeType": "text/plain",
            "filename": "",
            "body": {"data": b64(body.encode())},
        }
    ]
    data = {}
    for i, (filename, content) in enumerate(pdfs, start=1):
        data[str(i)] = content
        parts.append(
            {
                "partId": str(i),
                "mimeType": "application/octet-stream",
                "filename": filename,
                "body": {},
            }
        )
    return {
        "id": message_id,
        "labelIds": list(labels),
        "internalDate": str(date_ms),
        "payload": {
            "mimeType": "multipart/mixed",
            "filename": "",
            "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}],
            "parts": parts,
        },
        "_data": data,
    }


class FakeGmail:
    """Implements users().{getProfile,messages,history}; ``calls`` logs requests."""

    def __init__(self, email: str = "me@example.com", page_size: int = 2) -> None:
        self.email = email
        self.page_size = page_size
        self.messages_by_id: dict[str, dict[str, Any]] = {}
        self.log: list[tuple[int, str]] = []  # (history id, message id)
        self.history_id = 100
        self.oldest_history_id = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.errors: dict[tuple[str, str | None], int] = {}  # (call, message id) -> HTTP status
        self._generation = 0

    def deliver(self, message: dict[str, Any]) -> None:
        self.history_id += 1
        self.messages_by_id[message["id"]] = message
        self.log.append((self.history_id, message["id"]))

    def count(self, name: str) -> int:
        return sum(1 for call, _ in self.calls if call == name)

    # --- service surface ----------------------------------------------------

    def users(self) -> Any:
        return SimpleNamespace(
            getProfile=lambda **kw: self._request("profile", kw, self._profile),
            history=lambda: SimpleNamespace(
                list=lambda **kw: self._request("history", kw, self._history)
            ),
            messages=lambda: SimpleNamespace(
                list=lambda **kw: self._request("list", kw, self._list),
                get=lambda **kw: self._request("get", kw, self._get),
                attachments=lambda: SimpleNamespace(
                    get=lambda **kw: self._request("attachment", kw, self._attachment)
                ),
            ),
        )

    def _request(self, name: str, kwargs: dict[str, Any], handler: Any) -> Any:
        def execute(num_retries: int = 0) -> dict[str, Any]:
            self.calls.append((name, kwargs))
            message_id = kwargs.get("messageId") or kwargs.get("id")
            status = self.errors.get((name, message_id)) or self.errors.get((name, None))
            if status:
                raise self._http_error(status)
            return handler(kwargs)

        return SimpleNamespace(execute=execute)

    @staticmethod
    def _http_error(status: int) -> HttpError:
        return HttpError(httplib2.Response({"status": status}), b"{}", uri="fake")

    def _page(self, items: list[Any], key: str, token: str | None) -> dict[str, Any]:
        start = int(token or 0)
        page: dict[str, Any] = {key: items[start : start + self.page_size]}
        if start + self.page_size < len(items):
            page["nextPageToken"] = str(start + self.page_size)
        return page

    def _profile(self, kw: dict[str, Any]) -> dict[str, Any]:
        return {"emailAddress": self.email, "historyId": str(self.history_id)}

    def _history(self, kw: dict[str, Any]) -> dict[str, Any]:
        start = int(kw["startHistoryId"])
        if start < self.oldest_history_id:
            raise self._http_error(404)
        # Gmail may repeat a message in several records.
        records = [
            {"id": str(h), "messagesAdded": [{"message": {"id": m}}] * 2}
            for h, m in self.log
            if h > start
        ]
        return self._page(records, "history", kw["pageToken"])

    def _list(self, kw: dict[str, Any]) -> dict[str, Any]:
        after = int(kw["q"].rpartition("after:")[2]) * 1000
        until = re.search(r"before:(\d+)", kw["q"])
        before = int(until.group(1)) * 1000 if until else float("inf")
        with_pdf = not kw["q"].startswith("-filename:pdf")
        found = [
            {"id": m["id"]}
            for m in sorted(self.messages_by_id.values(), key=lambda m: -int(m["internalDate"]))
            if after <= int(m["internalDate"]) < before and bool(m["_data"]) == with_pdf
        ]
        return self._page(found, "messages", kw["pageToken"])

    def _get(self, kw: dict[str, Any]) -> dict[str, Any]:
        message = self.messages_by_id.get(kw["id"])
        if message is None:
            raise self._http_error(404)
        # Real attachment ids differ between fetches of the same message.
        self._generation += 1
        for part in message["payload"]["parts"][1:]:
            part["body"]["attachmentId"] = f"{part['partId']}:{self._generation}"
        return {k: v for k, v in message.items() if k != "_data"}

    def _attachment(self, kw: dict[str, Any]) -> dict[str, Any]:
        part_id = kw["id"].partition(":")[0]
        return {"data": b64(self.messages_by_id[kw["messageId"]]["_data"][part_id])}
