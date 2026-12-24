"""Self-review MCP server: read-only report on the bot's recent activity.

Compile-only stub: behavior is specified by tests/test_self_review_server.py.

Report shape:
    {
      "tasks": {task_id: {"runs", "outcomes": {outcome: count},
                          "avg_duration_s", "last_error",
                          "name", "enabled"}},   # last two only if it still exists
      "stale_tasks": [{"id", "name", "reason"}],
      "messages": {"total", "failed", "failures_by_category": {category: count},
                   "requests": [{"ts", "text", ...}]},
    }
"""

from __future__ import annotations

from typing import Any

from claude_agent_sdk import SdkMcpTool, tool


@tool(
    "self_review_report",
    "Not implemented.",
    {"type": "object", "properties": {}},
)
async def self_review_report(args: dict[str, Any]) -> dict[str, Any]:
    raise NotImplementedError


SELF_REVIEW_TOOLS: list[SdkMcpTool] = [self_review_report]
