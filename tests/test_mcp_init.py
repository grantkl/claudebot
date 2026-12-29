"""Tests for src.mcp module (build_mcp_servers)."""

import sys
from unittest.mock import MagicMock, patch

import pytest

# Mock SDK before importing source modules
sys.modules.setdefault("claude_agent_sdk", MagicMock())

# Mock dependent MCP server modules to avoid import-time side effects
sys.modules.setdefault("src.mcp.sonos_server", MagicMock())
sys.modules.setdefault("src.mcp.homekit_server", MagicMock())
sys.modules.setdefault("src.mcp.gmail_server", MagicMock())
sys.modules.setdefault("src.mcp.flight_watch_server", MagicMock())
sys.modules.setdefault("src.mcp.stocks_server", MagicMock())
sys.modules.setdefault("src.mcp.calendar_server", MagicMock())
sys.modules.setdefault("src.mcp.deploy_server", MagicMock())
sys.modules.setdefault("src.mcp.webull_server", MagicMock())

from src.mcp import _resolve_amadeus_path, build_mcp_servers  # noqa: E402


class TestBuildMcpServersMemory:
    @patch.dict("os.environ", {"MEMORY_MCP_URL": "http://memory:8765/mcp"}, clear=False)
    def test_memory_is_in_process_proxy_not_direct_http(self):
        """The shared memory server must never be handed to sessions directly;
        sessions get the per-user scoping proxy instead."""
        servers = build_mcp_servers()
        assert "memory" in servers
        mem = servers["memory"]
        assert not (isinstance(mem, dict) and mem.get("type") == "http")

    @patch.dict("os.environ", {}, clear=False)
    def test_memory_absent_without_url(self):
        import os
        os.environ.pop("MEMORY_MCP_URL", None)
        assert "memory" not in build_mcp_servers()


class TestBuildMcpServersFlights:
    @patch("src.mcp._resolve_amadeus_path", return_value="/usr/lib/node_modules/@privilegemendes/amadeus-mcp-server/dist/index.js")
    @patch.dict("os.environ", {"FLIGHTS_ENABLED": "true", "AMADEUS_CLIENT_ID": "test-id", "AMADEUS_CLIENT_SECRET": "test-secret"}, clear=False)
    def test_amadeus_enabled_when_flights_enabled(self, mock_resolve):
        """Amadeus is loaded when FLIGHTS_ENABLED and path resolves."""
        servers = build_mcp_servers()
        assert "flights" in servers
        assert servers["flights"]["type"] == "stdio"
        assert servers["flights"]["command"] == "node"

    @patch("src.mcp._resolve_amadeus_path", return_value="/some/path/index.js")
    @patch.dict("os.environ", {"FLIGHTS_ENABLED": "false"}, clear=False)
    def test_flights_disabled(self, mock_resolve):
        servers = build_mcp_servers()
        assert "flights" not in servers

    @patch.dict("os.environ", {}, clear=False)
    def test_flights_not_set_in_env(self):
        import os
        os.environ.pop("FLIGHTS_ENABLED", None)
        servers = build_mcp_servers()
        assert "flights" not in servers


class TestBuildMcpServersGoogleFlights:
    @patch.dict("os.environ", {"GOOGLE_FLIGHTS_ENABLED": "true"}, clear=False)
    def test_google_flights_enabled(self):
        servers = build_mcp_servers()
        assert "google_flights" in servers
        assert servers["google_flights"]["type"] == "stdio"
        assert servers["google_flights"]["command"] == "mcp-server-google-flights"

    @patch.dict("os.environ", {"GOOGLE_FLIGHTS_ENABLED": "true", "SERPAPI_API_KEY": "test-key"}, clear=False)
    def test_google_flights_with_serpapi_key(self):
        servers = build_mcp_servers()
        assert servers["google_flights"]["env"]["SERPAPI_API_KEY"] == "test-key"

    @patch.dict("os.environ", {"GOOGLE_FLIGHTS_ENABLED": "false"}, clear=False)
    def test_google_flights_disabled(self):
        servers = build_mcp_servers()
        assert "google_flights" not in servers


class TestBuildMcpServersFlightWatch:
    @patch("src.mcp._resolve_amadeus_path", return_value="/some/path/index.js")
    @patch.dict("os.environ", {"FLIGHTS_ENABLED": "true", "AMADEUS_CLIENT_ID": "id", "AMADEUS_CLIENT_SECRET": "secret"}, clear=False)
    def test_flight_watch_registered_when_flights_enabled(self, mock_resolve):
        servers = build_mcp_servers()
        assert "flight_watch" in servers

    @patch("src.mcp._resolve_amadeus_path", return_value="/some/path/index.js")
    @patch.dict("os.environ", {"FLIGHTS_ENABLED": "false"}, clear=False)
    def test_flight_watch_not_registered_when_flights_disabled(self, mock_resolve):
        servers = build_mcp_servers()
        assert "flight_watch" not in servers


class TestResolveAmadeusPath:
    @patch("src.mcp._subprocess.run")
    def test_returns_path_on_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="/path/to/index.js\n")
        result = _resolve_amadeus_path()
        assert result == "/path/to/index.js"

    @patch("src.mcp._subprocess.run")
    def test_returns_none_on_nonzero_exit(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="")
        result = _resolve_amadeus_path()
        assert result is None

    @patch("src.mcp._subprocess.run", side_effect=FileNotFoundError)
    def test_returns_none_when_node_not_found(self, mock_run):
        result = _resolve_amadeus_path()
        assert result is None

    @patch("src.mcp._subprocess.run")
    def test_returns_none_on_timeout(self, mock_run):
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="node", timeout=10)
        result = _resolve_amadeus_path()
        assert result is None



class TestBuildMcpServersStocks:
    @patch.dict("os.environ", {"STOCKS_ENABLED": "true"}, clear=False)
    def test_stocks_enabled(self):
        servers = build_mcp_servers()
        assert "stocks" in servers

    @patch.dict("os.environ", {"STOCKS_ENABLED": "false"}, clear=False)
    def test_stocks_disabled(self):
        servers = build_mcp_servers()
        assert "stocks" not in servers


class TestBuildMcpServersWebSearch:
    def test_web_search_not_an_mcp_server(self):
        """web_search is a built-in Claude tool, not an MCP server."""
        servers = build_mcp_servers()
        assert "web_search" not in servers


class TestBuildMcpServersCalendar:
    @patch.dict(
        "os.environ",
        {"GMAIL_CREDENTIALS_FILE": "/path/to/creds.json", "GMAIL_TOKEN_FILE": "/path/to/token.json"},
        clear=False,
    )
    def test_calendar_loaded_when_gmail_credentials_set(self):
        """Calendar piggybacks on Gmail credentials and should be loaded when both are present."""
        servers = build_mcp_servers()
        assert "calendar" in servers

    @patch.dict("os.environ", {}, clear=False)
    def test_calendar_not_loaded_when_gmail_credentials_missing(self):
        """Calendar should not be loaded when Gmail credential env vars are absent."""
        import os
        os.environ.pop("GMAIL_CREDENTIALS_FILE", None)
        os.environ.pop("GMAIL_TOKEN_FILE", None)
        servers = build_mcp_servers()
        assert "calendar" not in servers

    @patch.dict(
        "os.environ",
        {"GMAIL_CREDENTIALS_FILE": "/path/to/creds.json"},
        clear=False,
    )
    def test_calendar_not_loaded_when_only_credentials_file_set(self):
        """Calendar should not load when only GMAIL_CREDENTIALS_FILE is set (no token)."""
        import os
        os.environ.pop("GMAIL_TOKEN_FILE", None)
        servers = build_mcp_servers()
        assert "calendar" not in servers

    @patch.dict(
        "os.environ",
        {"GMAIL_TOKEN_FILE": "/path/to/token.json"},
        clear=False,
    )
    def test_calendar_not_loaded_when_only_token_file_set(self):
        """Calendar should not load when only GMAIL_TOKEN_FILE is set (no credentials)."""
        import os
        os.environ.pop("GMAIL_CREDENTIALS_FILE", None)
        servers = build_mcp_servers()
        assert "calendar" not in servers


class TestBuildMcpServersDeploy:
    @patch.dict("os.environ", {"DEPLOY_ENABLED": "true"}, clear=False)
    def test_deploy_enabled(self):
        """Deploy tools are loaded when DEPLOY_ENABLED=true."""
        servers = build_mcp_servers()
        assert "deploy" in servers

    @patch.dict("os.environ", {"DEPLOY_ENABLED": "false"}, clear=False)
    def test_deploy_disabled(self):
        """Deploy tools are NOT loaded when DEPLOY_ENABLED=false."""
        servers = build_mcp_servers()
        assert "deploy" not in servers

    @patch.dict("os.environ", {}, clear=False)
    def test_deploy_not_set_in_env(self):
        """Deploy tools are NOT loaded when DEPLOY_ENABLED is not set."""
        import os
        os.environ.pop("DEPLOY_ENABLED", None)
        servers = build_mcp_servers()
        assert "deploy" not in servers


class TestBuildMcpServersWebull:
    @patch.dict("os.environ", {"OPTIONS_TRADING_ENABLED": "true"}, clear=False)
    def test_webull_enabled(self):
        """Webull tools are loaded when OPTIONS_TRADING_ENABLED=true."""
        servers = build_mcp_servers()
        assert "webull" in servers

    @patch.dict("os.environ", {"OPTIONS_TRADING_ENABLED": "false"}, clear=False)
    def test_webull_disabled(self):
        """Webull tools are NOT loaded when OPTIONS_TRADING_ENABLED=false."""
        servers = build_mcp_servers()
        assert "webull" not in servers

    @patch.dict("os.environ", {}, clear=False)
    def test_webull_not_set_in_env(self):
        """Webull tools are NOT loaded when OPTIONS_TRADING_ENABLED is not set."""
        import os
        os.environ.pop("OPTIONS_TRADING_ENABLED", None)
        servers = build_mcp_servers()
        assert "webull" not in servers


class TestBuildMcpServersSelfReview:
    @patch.dict("os.environ", {"SCHEDULER_ENABLED": "true"}, clear=False)
    def test_registered_when_scheduler_enabled(self):
        sdk = sys.modules["claude_agent_sdk"]
        with patch.object(sdk, "create_sdk_mcp_server") as create:
            servers = build_mcp_servers()
        from src.mcp.self_review_server import SELF_REVIEW_TOOLS

        assert "self_review" in servers
        [call] = [c for c in create.call_args_list if c.kwargs["name"] == "self_review"]
        assert call.kwargs["tools"] is SELF_REVIEW_TOOLS

    @patch.dict("os.environ", {"SCHEDULER_ENABLED": "false"}, clear=False)
    def test_not_registered_when_scheduler_disabled(self):
        assert "self_review" not in build_mcp_servers()

    def test_not_available_below_superuser(self):
        from src.authorized_users import AUTHORIZED_MCP_SERVERS, EVERYONE_MCP_SERVERS

        assert "self_review" not in AUTHORIZED_MCP_SERVERS
        assert "self_review" not in EVERYONE_MCP_SERVERS


class TestBuildMcpServersImageSearch:
    @pytest.mark.parametrize("key,present", [("test-key", True), ("", False)])
    def test_loaded_only_with_serpapi_key(self, key, present):
        with patch.dict("os.environ", {"SERPAPI_API_KEY": key}), \
             patch.dict(sys.modules, {"src.mcp.image_search_server": MagicMock()}):
            assert ("image_search" in build_mcp_servers()) is present

    def test_not_available_to_lower_tiers(self):
        from src.authorized_users import AUTHORIZED_MCP_SERVERS, EVERYONE_MCP_SERVERS
        assert "image_search" not in AUTHORIZED_MCP_SERVERS | EVERYONE_MCP_SERVERS
