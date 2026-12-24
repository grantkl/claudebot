"""Google login shared by the Gmail and Calendar servers."""

from __future__ import annotations

import json
import os
from typing import Any

# Both servers save refreshed tokens to the same file, and a token only works
# for the scopes it was refreshed with, so they must always ask for all of them.
SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
]


def load_google_credentials() -> Any:
    """Load credentials from GMAIL_TOKEN_FILE.

    Refreshes a token that is expired or lacks a scope, and writes it back.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token_file = os.environ["GMAIL_TOKEN_FILE"]
    with open(token_file) as f:
        info = json.load(f)
    creds = Credentials.from_authorized_user_info(info, scopes=SCOPES)

    missing_scope = not set(SCOPES) <= set(info.get("scopes") or [])
    if creds.refresh_token and (creds.expired or missing_scope):
        creds.refresh(Request())
        with open(token_file, "w") as f:
            f.write(creds.to_json())
    return creds
