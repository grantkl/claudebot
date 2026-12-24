"""Automatic per-user memory recall and capture.

Stub: the interface is fixed by tests/test_auto_memory.py; no behavior yet.

``src.mcp.memory_server._call_upstream`` must be looked up at call time (import
it inside the function), not at module import: claude_client imports this module.
"""

from __future__ import annotations

import logging
from typing import Any

from claude_agent_sdk import (  # noqa: F401
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
    query,
)

logger = logging.getLogger(__name__)

RECALL_TIMEOUT_SECONDS = 5


async def recall(user_id: str, query: str) -> str | None:
    raise NotImplementedError


async def _extract(messages: list[str], existing: list[dict[str, Any]]) -> str:
    raise NotImplementedError


async def capture(user_id: str, messages: list[str]) -> None:
    raise NotImplementedError
