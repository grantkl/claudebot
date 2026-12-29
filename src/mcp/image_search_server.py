"""Reverse image search MCP server tool (Google Lens via SerpApi)."""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import urlsplit

import httpx

from claude_agent_sdk import SdkMcpTool, tool

# SerpApi takes its key in the query string, and httpx logs full request URLs
# at INFO. Keep the key out of the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)

SERPAPI_URL = "https://serpapi.com/search.json"
SEARCH_TYPES = ("visual_matches", "exact_matches")
DEFAULT_LIMIT = 20
MAX_LIMIT = 60


def _text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _error(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _format_matches(matches: list[dict[str, Any]], limit: int) -> str:
    shown = matches[:limit]
    lines = [f"Showing {len(shown)} of {len(matches)} match(es). Lookalikes are common: compare photos before trusting one."]
    for i, match in enumerate(shown, 1):
        lines.append(f"{i}. {match.get('title') or 'Untitled'} ({match.get('source') or 'unknown source'})")
        lines.append(f"   Page: {match.get('link') or 'N/A'}")
        image = match.get("image") or match.get("thumbnail")
        if image:
            lines.append(f"   Image: {image}")
    return "\n".join(lines)


@tool(
    "reverse_image_search",
    "Reverse image search with Google Lens (via SerpApi). Finds web pages showing the same or a similar image, "
    "e.g. to identify a house, product or place from a photo. Each call uses one search from a limited monthly quota.",
    {
        "type": "object",
        "properties": {
            "image_url": {
                "type": "string",
                "description": "Direct, publicly reachable http(s) URL of the image. Not a local path or a web page.",
            },
            "query": {
                "type": "string",
                "description": "Optional words to narrow visual matches, e.g. 'Seattle home for sale'.",
            },
            "search_type": {
                "type": "string",
                "enum": list(SEARCH_TYPES),
                "description": "visual_matches (default) finds similar images; exact_matches finds pages using this same image.",
            },
            "limit": {
                "type": "integer",
                "description": f"Maximum matches to return (default {DEFAULT_LIMIT}, max {MAX_LIMIT}).",
            },
        },
        "required": ["image_url"],
    },
)
async def reverse_image_search(args: dict[str, Any]) -> dict[str, Any]:
    api_key = os.environ.get("SERPAPI_API_KEY", "")
    if not api_key:
        return _error("SERPAPI_API_KEY is not configured.")

    image_url = str(args.get("image_url") or "").strip()
    try:
        parts = urlsplit(image_url)
        valid = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid:
        return _error("image_url must be a public http(s) URL.")

    search_type = args.get("search_type") or "visual_matches"
    if search_type not in SEARCH_TYPES:
        return _error(f"Invalid search_type. Must be one of: {', '.join(SEARCH_TYPES)}")

    try:
        limit = max(1, min(int(args.get("limit") or DEFAULT_LIMIT), MAX_LIMIT))
    except (TypeError, ValueError):
        return _error("limit must be a whole number.")

    params = {
        "engine": "google_lens",
        "url": image_url,
        "type": search_type,
        "hl": "en",
        "country": "us",
        "api_key": api_key,
    }
    if args.get("query"):
        params["q"] = str(args["query"])

    # Errors never include exception text, which could contain the key.
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.get(SERPAPI_URL, params=params)
        if resp.status_code == 401:
            return _error("SerpApi rejected the API key. Check SERPAPI_API_KEY.")
        if resp.status_code == 429:
            return _error("SerpApi's search quota or rate limit has been reached.")
        if resp.status_code >= 400:
            return _error(f"SerpApi error (HTTP {resp.status_code}).")
        data = resp.json()
    except httpx.TimeoutException:
        return _error("The image search timed out.")
    except httpx.HTTPError as e:
        return _error(f"Could not reach SerpApi ({type(e).__name__}).")
    except ValueError:
        return _error("SerpApi returned an unreadable response.")

    matches = data.get(search_type) or []
    if matches:
        return _text(_format_matches(matches, limit))
    # SerpApi reports "no results" through the same field as real errors.
    message = str(data.get("error") or "")
    if message and "returned any results" not in message:
        return _error(f"SerpApi error: {message.replace(api_key, '[key]')[:200]}")
    return _text("No matches found for this image.")


IMAGE_SEARCH_TOOLS: list[SdkMcpTool] = [reverse_image_search]
