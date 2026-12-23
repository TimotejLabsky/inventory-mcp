"""Gmail API access: OAuth tokens, error mapping and incremental sync.

The tokens file maps mailbox address to OAuth refresh credentials::

    {"accounts": {"you@example.com": {"refresh_token": ..., "client_id": ...,
                                      "client_secret": ..., "token_uri": ...}}}

It is mounted read-only from a secret in production. Access tokens are
refreshed in memory and never written back.
"""

from __future__ import annotations

import base64
import binascii
import http.client
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from inventory_mcp.config import Account, ConfigError, Settings
from inventory_mcp.gmail.search import CANCELLED_SEARCH, ORDER_SEARCH

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

API_RETRIES = 3
"""Retries (exponential backoff) by googleapiclient for 429/5xx/network errors."""

RESYNC_MARGIN = timedelta(days=2)
"""Overlap added when an expired historyId forces a date-based resync."""

_MESSAGE_LEVEL_STATUSES = {400, 404, 410}


class GmailError(Exception):
    """A Gmail call failed.

    ``fatal`` errors (auth, quota, server, network) concern the whole mailbox,
    so the scan stops; the others concern a single message.
    """

    def __init__(self, message: str, *, status: int | None = None, fatal: bool = True) -> None:
        super().__init__(message)
        self.status = status
        self.fatal = fatal


def load_tokens(path: Path) -> dict[str, dict[str, Any]]:
    """Load ``{lower-case email: credentials}``; never includes content in errors."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"Gmail tokens file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read Gmail tokens file {path}: {type(exc).__name__}") from None
    except ValueError:
        raise ConfigError(f"Gmail tokens file {path} is not valid JSON") from None
    accounts = document.get("accounts") if isinstance(document, dict) else None
    if not isinstance(accounts, dict) or not all(isinstance(v, dict) for v in accounts.values()):
        raise ConfigError(f"Gmail tokens file {path} has no 'accounts' mapping")
    return {email.lower(): info for email, info in accounts.items()}


def build_service(account: Account, settings: Settings) -> Any:
    """Build an authenticated Gmail v1 service for one account."""
    info = load_tokens(settings.gmail_tokens_file).get(account.email)
    if info is None:
        raise ConfigError(f"no Gmail token for account {account.name!r}; run oauth_bootstrap.py")
    try:
        credentials = Credentials.from_authorized_user_info(info, scopes=SCOPES)
    except (ValueError, TypeError, AttributeError):
        raise ConfigError(f"Gmail token for account {account.name!r} is incomplete") from None
    try:
        credentials.refresh(Request())
    except RefreshError:
        raise GmailError(
            f"Google rejected the refresh token of account {account.name!r}; "
            "run oauth_bootstrap.py again"
        ) from None
    except TransportError as exc:
        raise GmailError("cannot reach Google to refresh the access token") from exc
    return build("gmail", "v1", credentials=credentials, cache_discovery=False)


ServiceFactory = Callable[[Account, Settings], Any]


class GmailClient:
    """The few read-only Gmail calls the scan needs, with uniform errors."""

    def __init__(self, service: Any) -> None:
        self._users = service.users()

    @staticmethod
    def _execute(request: Any) -> dict[str, Any]:
        try:
            return request.execute(num_retries=API_RETRIES)
        except HttpError as exc:
            status = int(exc.resp.status)
            raise GmailError(
                f"Gmail API returned HTTP {status}",
                status=status,
                fatal=status not in _MESSAGE_LEVEL_STATUSES,
            ) from exc
        except RefreshError:
            raise GmailError("Google rejected the refresh token") from None
        except (
            TransportError, httplib2.HttpLib2Error, http.client.HTTPException, OSError
        ) as exc:
            raise GmailError(f"Gmail API unreachable: {type(exc).__name__}") from exc

    def profile(self) -> dict[str, Any]:
        return self._execute(self._users.getProfile(userId="me"))

    def search(self, query: str, limit: int) -> tuple[list[str], bool]:
        """Message ids matching ``query``, newest first, and whether ``limit`` cut it."""
        ids: list[str] = []
        page_token = None
        while True:
            page = self._execute(
                self._users.messages().list(
                    userId="me", q=query, maxResults=min(500, limit), pageToken=page_token
                )
            )
            ids.extend(message["id"] for message in page.get("messages", []))
            page_token = page.get("nextPageToken")
            if len(ids) > limit or (len(ids) == limit and page_token):
                return ids[:limit], True
            if not page_token:
                return ids, False

    def added_since(self, history_id: str) -> list[str]:
        """Ids of messages added after ``history_id``, oldest first, no repeats."""
        ids: dict[str, None] = {}
        page_token = None
        while True:
            page = self._execute(
                self._users.history().list(
                    userId="me",
                    startHistoryId=history_id,
                    historyTypes=["messageAdded"],
                    maxResults=500,
                    pageToken=page_token,
                )
            )
            for record in page.get("history", []):
                for added in record.get("messagesAdded", []):
                    ids[added["message"]["id"]] = None
            page_token = page.get("nextPageToken")
            if not page_token:
                return list(ids)

    def message(self, message_id: str) -> dict[str, Any]:
        return self._execute(self._users.messages().get(userId="me", id=message_id, format="full"))

    def attachment(self, message_id: str, attachment_id: str) -> bytes:
        body = self._execute(
            self._users.messages().attachments().get(
                userId="me", messageId=message_id, id=attachment_id
            )
        )
        return decode_base64url(body.get("data", ""))


def decode_base64url(data: str) -> bytes:
    """Decode Gmail's base64url, with or without padding."""
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (binascii.Error, ValueError) as exc:
        raise GmailError("Gmail returned undecodable data", fatal=False) from exc


@dataclass(frozen=True)
class Changes:
    """Messages to examine, and the cursor to store once they are archived."""

    mode: str  # backfill | incremental | resync
    message_ids: list[str]
    history_id: str
    truncated: bool = False


def find_changes(
    client: GmailClient,
    account: Account,
    settings: Settings,
    history_id: str | None,
    last_scan_at: str | None,
    now: datetime,
) -> Changes:
    """Decide what to examine: history since the cursor, or a bounded search.

    The new cursor is read *before* listing, so mail arriving meanwhile is
    listed again next time rather than missed.
    """
    profile = client.profile()
    if str(profile.get("emailAddress", "")).lower() != account.email:
        # A swapped token would mix up mailboxes and their history ids.
        raise GmailError(
            f"the token of account {account.name!r} belongs to a different mailbox than configured"
        )
    new_history_id = str(profile["historyId"])

    mode = "backfill"
    since = now - timedelta(days=min(settings.backfill_step_days, settings.backfill_days))
    if history_id:
        try:
            return Changes("incremental", client.added_since(history_id), new_history_id)
        except GmailError as exc:
            if exc.status != 404:
                raise
        mode = "resync"
        if last_scan_at:
            since = datetime.fromisoformat(last_scan_at) - RESYNC_MARGIN
        logger.warning("history id of account %s expired; resyncing by date", account.name)

    ids, truncated = find_between(client, settings, since)
    return Changes(mode, ids, new_history_id, truncated)


def find_between(
    client: GmailClient, settings: Settings, since: datetime, until: datetime | None = None
) -> tuple[list[str], bool]:
    """Messages of a period worth examining, and whether the limit cut them off."""
    period, limit = f"after:{int(since.timestamp())}", settings.backfill_max_messages
    if until:
        period = f"before:{int(until.timestamp())} {period}"
    ids, truncated = client.search(f"filename:pdf {period}", limit)
    if settings.order_emails:
        # Oldest first: of several emails about one order, the first is kept.
        orders, cut = client.search(f"{ORDER_SEARCH} {period}", limit)
        known = set(ids)
        ids += [i for i in reversed(orders) if i not in known]
        cancelled, more = client.search(f"{CANCELLED_SEARCH} {period}", limit)
        known = set(ids)
        ids += [i for i in reversed(cancelled) if i not in known]
        truncated = truncated or cut or more
    return ids, truncated
