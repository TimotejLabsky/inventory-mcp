#!/usr/bin/env python3
"""One-time Gmail OAuth bootstrap; run on a machine with a browser.

    python scripts/oauth_bootstrap.py --client-secret client_secret.json

Signs in one or more mailboxes with the gmail.readonly scope and stores their
refresh tokens in a single JSON file (mode 0600) in the format expected by
GMAIL_TOKENS_FILE. Mailboxes already in the file are kept, and signing one in
again replaces its token. Tokens are never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from inventory_mcp.config import ConfigError
from inventory_mcp.gmail.client import SCOPES, load_tokens

DEFAULT_OUTPUT = Path(".secret/gmail-tokens.json")  # .secret/ is gitignored


def write_tokens(path: Path, accounts: dict[str, dict[str, Any]]) -> None:
    """Atomically replace the tokens file; it is never readable by others."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tokens-")  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            os.fchmod(tmp.fileno(), 0o600)
            json.dump({"accounts": accounts}, tmp, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def authorize(client_secret: Path) -> tuple[str, dict[str, Any]]:
    """Run the browser flow for one mailbox; return its address and credentials."""
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), scopes=SCOPES)
    # prompt=consent makes Google issue a refresh token on repeated sign-ins too.
    credentials = flow.run_local_server(port=0, prompt="select_account consent")
    if not credentials.refresh_token:
        raise SystemExit("Google returned no refresh token; nothing was saved.")
    service = build("gmail", "v1", credentials=credentials, cache_discovery=False)
    email = service.users().getProfile(userId="me").execute()["emailAddress"].lower()
    # The short-lived access token is left out: the server refreshes on every scan.
    return email, {
        "type": "authorized_user",
        "client_id": credentials.client_id,
        "client_secret": credentials.client_secret,
        "refresh_token": credentials.refresh_token,
        "token_uri": credentials.token_uri,
        "scopes": SCOPES,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--client-secret", type=Path, required=True,
                        help="OAuth client JSON (Desktop app) from the Google Cloud console")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT,
                        help="tokens file to create or extend (default: %(default)s)")
    args = parser.parse_args(argv)

    try:
        accounts = load_tokens(args.output) if args.output.exists() else {}
    except ConfigError as exc:
        print(f"{exc}; move it away first.", file=sys.stderr)
        return 1

    while True:
        email, info = authorize(args.client_secret)
        accounts[email] = info
        write_tokens(args.output, accounts)  # save each one before the next sign-in
        print(f"Saved {email} to {args.output} ({len(accounts)} account(s)).")
        if input("Add another account? [y/N] ").strip().lower() not in ("y", "yes"):
            return 0


if __name__ == "__main__":
    sys.exit(main())
