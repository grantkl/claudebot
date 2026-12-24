"""Gmail and Calendar share one token file, so they must share its scopes."""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.modules.setdefault("claude_agent_sdk", MagicMock())

GMAIL = "https://www.googleapis.com/auth/gmail.modify"
CALENDAR = "https://www.googleapis.com/auth/calendar"


class FakeCredentials:
    """Like google's Credentials: a token carries only the scopes it was refreshed with."""

    def __init__(self, info, scopes):
        self.scopes = scopes
        self.token_scopes = info["scopes"]
        self.expired = info["expired"]
        self.refresh_token = "refresh"

    @classmethod
    def from_authorized_user_file(cls, path, scopes=None):
        with open(path) as f:
            return cls(json.load(f), scopes)

    @classmethod
    def from_authorized_user_info(cls, info, scopes=None):
        return cls(info, scopes)

    def refresh(self, _request):
        self.token_scopes = self.scopes
        self.expired = False

    def to_json(self):
        return json.dumps({"scopes": self.token_scopes, "expired": self.expired})


@pytest.fixture
def load(tmp_path, monkeypatch):
    """load(service) builds that service as after a restart; returns its credentials."""
    from src.mcp import calendar_server, gmail_server

    token_file = tmp_path / "token.json"
    monkeypatch.setenv("GMAIL_CREDENTIALS_FILE", str(tmp_path / "creds.json"))
    monkeypatch.setenv("GMAIL_TOKEN_FILE", str(token_file))
    build = MagicMock()
    modules = {
        "google": MagicMock(), "google.auth": MagicMock(), "google.auth.transport": MagicMock(),
        "google.auth.transport.requests": MagicMock(), "google.oauth2": MagicMock(),
        "google.oauth2.credentials": MagicMock(Credentials=FakeCredentials),
        "googleapiclient": MagicMock(), "googleapiclient.discovery": MagicMock(build=build),
    }

    def _load(service):
        monkeypatch.setattr(gmail_server, "_gmail_service", None)
        monkeypatch.setattr(calendar_server, "_calendar_service", None)
        with patch.dict(sys.modules, modules):
            {"gmail": gmail_server._get_gmail_service,
             "calendar": calendar_server._get_calendar_service}[service]()
        return build.call_args.kwargs["credentials"]

    _load.token_file = token_file
    return _load


@pytest.mark.parametrize("first, second", [("calendar", "gmail"), ("gmail", "calendar")])
def test_token_refreshed_by_one_service_works_for_the_other(load, first, second):
    load.token_file.write_text(json.dumps({"scopes": [GMAIL, CALENDAR], "expired": True}))
    load(first)
    assert set(load(second).token_scopes) == {GMAIL, CALENDAR}


def test_saved_token_missing_a_scope_is_refreshed_before_it_expires(load):
    load.token_file.write_text(json.dumps({"scopes": [CALENDAR], "expired": False}))
    assert set(load("gmail").token_scopes) == {GMAIL, CALENDAR}
    assert set(json.loads(load.token_file.read_text())["scopes"]) == {GMAIL, CALENDAR}


def test_valid_token_is_not_refreshed(load):
    load.token_file.write_text(json.dumps({"scopes": [GMAIL, CALENDAR], "expired": False}))
    with patch.object(FakeCredentials, "refresh") as refresh:
        load("gmail")
    refresh.assert_not_called()
