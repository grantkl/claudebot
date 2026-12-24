"""Self-review MCP server: read-only report on the bot's recent activity.

Report shape:
    {
      "tasks": {task_id: {"runs", "outcomes": {outcome: count},
                          "avg_duration_s", "last_error",
                          "name", "enabled"}},   # last two only if it still exists
      "stale_tasks": [{"id", "name", "reason"}],
      "messages": {"total", "failed", "rate_limited",
                   "failures_by_category": {category: count},
                   "requests": [{"ts", "text", "outcome"}]},
    }
"""

from __future__ import annotations

import json
import os
from collections import Counter
from typing import Any

from claude_agent_sdk import SdkMcpTool, tool

from .. import activity_log
from .scheduler_server import _error, _get_scheduler, _requester, _text

_MAX_REQUESTS = 100


def _superuser_ids() -> set[str]:
    return {uid.strip() for uid in os.environ.get("SUPERUSER_IDS", "").split(",") if uid.strip()}


def _summarize_tasks(
    entries: list[dict[str, Any]], definitions: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    runs_by_task: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        runs_by_task.setdefault(entry["task_id"], []).append(entry)

    tasks: dict[str, dict[str, Any]] = {}
    for task_id, runs in runs_by_task.items():
        errors = [r["error"] for r in runs if "error" in r]
        tasks[task_id] = {
            "runs": len(runs),
            "outcomes": Counter(r["outcome"] for r in runs),
            "avg_duration_s": round(sum(r["duration_s"] for r in runs) / len(runs), 2),
            "last_error": errors[-1] if errors else None,
        }
    for d in definitions:
        if d["id"] in tasks:
            tasks[d["id"]].update(name=d["name"], enabled=d["enabled"])
    return tasks


def _stale_tasks(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    stale = []
    for d in definitions:
        failures = d["consecutive_failures"]
        if d["run_once"] and not d["enabled"] and d["last_run"]:
            continue  # one-time task that ran and disabled itself
        if d["schedule_error"]:
            reason = f"invalid schedule: {d['schedule_error']}"
        elif not d["enabled"]:
            reason = "disabled"
        # Only the circuit breaker counts: manual pauses are deliberate and
        # rate-limit pauses lift themselves.
        elif d["paused"] and not d["rate_limit_paused"] and failures >= 5:
            reason = f"auto-paused after {failures} consecutive failures"
        else:
            continue
        stale.append({"id": d["id"], "name": d["name"], "reason": reason})
    return stale


def _summarize_messages(entries: list[dict[str, Any]], requester: str) -> dict[str, Any]:
    failed = [e for e in entries if e["outcome"] == "failed"]
    requests = [
        {"ts": e["ts"], "text": e["text"], "outcome": e["outcome"]}
        for e in reversed(entries)
        if e["user_id"] == requester and "text" in e
    ]
    return {
        "total": len(entries),
        "failed": len(failed),
        "rate_limited": sum(e["outcome"] == "rate_limited" for e in entries),
        "failures_by_category": Counter(e["error_category"] for e in failed),
        "requests": requests[:_MAX_REQUESTS],
    }


@tool(
    "self_review_report",
    "Report on the bot's own recent activity: scheduled task outcomes and errors, "
    "stale tasks (disabled, auto-paused or invalid schedule), message failures, and your own recent "
    "requests. Read-only. Superusers only.",
    {
        "type": "object",
        "properties": {
            "days": {
                "type": "integer",
                "minimum": 1,
                "maximum": 30,
                "description": "How many days back to look (default 7)",
            },
        },
    },
)
async def self_review_report(args: dict[str, Any]) -> dict[str, Any]:
    # Checked here as well as by tier: a hand-edited tasks.yaml skips the
    # owner-tier validation, and ownerless tasks run with no user.
    requester = _requester()
    if requester is None or requester not in _superuser_ids():
        return _error("This report is only available to superusers.")

    days = args.get("days", 7)
    if type(days) is not int or not 1 <= days <= 30:  # bool is an int subclass
        return _error("days must be an integer between 1 and 30.")

    try:
        definitions = _get_scheduler().list_tasks()
        activity_log.prune()
        entries = activity_log.read_since(days)
        report = {
            "tasks": _summarize_tasks([e for e in entries if e["kind"] == "task"], definitions),
            "stale_tasks": _stale_tasks(definitions),
            "messages": _summarize_messages(
                [e for e in entries if e["kind"] == "message"], requester,
            ),
        }
        return _text(json.dumps(report, indent=2))
    except Exception as e:
        return _error(f"Failed to build self-review report: {e}")


SELF_REVIEW_TOOLS: list[SdkMcpTool] = [self_review_report]
