"""Tests for the reverse image search MCP server tool."""

from __future__ import annotations

import importlib
import logging
import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest


# Build a mock claude_agent_sdk with a working @tool decorator
def _make_sdk_mock() -> MagicMock:
    sdk = MagicMock()
    sdk.SdkMcpTool = MagicMock

    def _tool(name: str, description: str, schema: Any) -> Any:
        def decorator(fn: Any) -> Any:
            wrapper = MagicMock()
            wrapper.handler = fn
            wrapper.__name__ = fn.__name__
            return wrapper
        return decorator

    sdk.tool = _tool
    return sdk


sys.modules["claude_agent_sdk"] = _make_sdk_mock()
sys.modules.pop("src.mcp.image_search_server", None)

from src.mcp import image_search_server  # noqa: E402

importlib.reload(image_search_server)

_search = image_search_server.reverse_image_search.handler
KEY = "secret-key"
URL = "https://example.com/house.jpg"
MATCH = {"title": "1 Main St", "source": "Redfin", "link": "https://r.example/1", "image": "https://r.example/1.jpg"}


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("SERPAPI_API_KEY", KEY)


async def _run(args: dict[str, Any], data: Any = None, status: int = 200, exc: Exception | None = None):
    resp = MagicMock(status_code=status)
    if isinstance(data, Exception):
        resp.json.side_effect = data
    else:
        resp.json.return_value = data or {}
    client = AsyncMock()
    client.get = AsyncMock(return_value=resp, side_effect=exc)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    with patch.object(image_search_server.httpx, "AsyncClient", return_value=client):
        result = await _search(args)
    return result, result["content"][0]["text"], client.get


@pytest.mark.asyncio
async def test_visual_matches_with_query():
    result, text, get = await _run({"image_url": URL, "query": "Seattle home"}, {"visual_matches": [MATCH]})
    assert not result.get("is_error")
    for value in MATCH.values():
        assert value in text
    params = get.call_args.kwargs["params"]
    assert params["engine"] == "google_lens"
    assert params["url"] == URL
    assert params["type"] == "visual_matches"
    assert params["q"] == "Seattle home"


@pytest.mark.asyncio
async def test_exact_matches():
    _, text, get = await _run({"image_url": URL, "search_type": "exact_matches"}, {"exact_matches": [MATCH]})
    assert "1 Main St" in text
    assert get.call_args.kwargs["params"]["type"] == "exact_matches"
    assert "q" not in get.call_args.kwargs["params"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,shown", [(2, 2), (999, 60), (-1, 1), (None, 20)])
async def test_limit(limit, shown):
    _, text, _ = await _run({"image_url": URL, "limit": limit}, {"visual_matches": [MATCH] * 70})
    assert f"Showing {shown} of 70" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    {}, {"image_url": "/tmp/house.jpg"}, {"image_url": "file:///etc/passwd"}, {"image_url": "http://[bad"},
    {"image_url": URL, "search_type": "nope"}, {"image_url": URL, "limit": "many"},
])
async def test_bad_input_does_not_spend_a_search(args):
    result, _, get = await _run(args)
    assert result["is_error"]
    get.assert_not_called()


@pytest.mark.asyncio
async def test_missing_key(monkeypatch):
    monkeypatch.delenv("SERPAPI_API_KEY")
    result, text, get = await _run({"image_url": URL})
    assert result["is_error"] and "SERPAPI_API_KEY" in text
    get.assert_not_called()


@pytest.mark.asyncio
async def test_no_results_is_not_an_error():
    result, text, _ = await _run({"image_url": URL}, {"error": "Google Lens hasn't returned any results for this query."})
    assert not result.get("is_error")
    assert "No matches" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs,expected", [
    ({"status": 401}, "rejected"),
    ({"status": 429}, "quota"),
    ({"status": 500}, "HTTP 500"),
    ({"exc": httpx.ReadTimeout(f"api_key={KEY}")}, "timed out"),
    ({"exc": httpx.ConnectError(f"api_key={KEY}")}, "Could not reach"),
    ({"data": ValueError(f"api_key={KEY}")}, "unreadable"),
    ({"data": {"error": f"Bad request api_key={KEY}"}}, "Bad request"),
])
async def test_failures_are_reported_without_the_key(kwargs, expected):
    result, text, _ = await _run({"image_url": URL}, **kwargs)
    assert result["is_error"]
    assert expected in text
    assert KEY not in text


def test_httpx_request_urls_are_not_logged():
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
