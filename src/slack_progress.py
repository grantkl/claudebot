"""Live progress for one Slack turn: a status line, plus a list of steps in DMs."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

logger = logging.getLogger(__name__)

STATUS = "is working on your request..."
# Slack drops the status after two minutes, or when another reply is posted.
STATUS_REFRESH_SECONDS = 60
# Pause between list updates; Slack allows about 100 a minute.
UPDATE_INTERVAL_SECONDS = 1.0
# Slack ends a live message after 10 minutes and marks open steps as failed.
MAX_LIST_SECONDS = 570
# Slack allows 50 steps per message; the last one counts the rest.
MAX_STEPS = 50
MAX_COMMENT_CHARS = 200

_BUILTIN_STEPS = {
    "Bash": "Running a command",
    "Read": "Reading a file",
    "Write": "Writing a file",
    "Edit": "Editing a file",
    "Glob": "Looking for files",
    "Grep": "Searching files",
    "WebSearch": "Searching the web",
    "WebFetch": "Reading a web page",
    "Agent": "Working on a subtask",
    "Task": "Working on a subtask",
}
# Bookkeeping tools, and ones whose content is shown in the reply itself.
_HIDDEN_TOOLS = {"ToolSearch", "TodoWrite", "AskUserQuestion", "EnterPlanMode", "ExitPlanMode"}


def step_title(tool_name: str) -> str | None:
    """Plain name for a tool call, or None if it isn't worth showing.

    Built from the tool's name only: inputs can hold private details.
    """
    if tool_name in _HIDDEN_TOOLS:
        return None
    if tool_name in _BUILTIN_STEPS:
        return _BUILTIN_STEPS[tool_name]
    if tool_name.startswith("mcp__"):
        _, server, tool = (tool_name.split("__", 2) + [""])[:3]
        action = tool.removeprefix(server).strip("_-") or tool
        return f"{_words(server).capitalize()}: {_words(action)}"
    return _words(tool_name)


def _words(name: str) -> str:
    return re.sub(r"[_-]+", " ", name).strip()


class SlackProgress:
    """Shows that a turn is running. Slack errors are logged, never raised.

    ``tool``, ``tool_done`` and ``comment`` only record the step; a background
    task sends it, so a slow Slack call never holds up Claude.
    """

    def __init__(self, client: Any, channel: str, thread_ts: str, show_steps: bool) -> None:
        self._client = client
        self._channel = channel
        self._thread_ts = thread_ts
        self._show_steps = show_steps
        self._titles: dict[str, str] = {}
        self._changed: dict[str, dict[str, str]] = {}  # updates not sent yet
        self._open: set[str] = set()
        self._extra = 0  # steps beyond MAX_STEPS
        self._wake = asyncio.Event()
        self._stopping = False
        self._final_title = "Done"
        self._list_ts: str | None = None
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        self._tasks.append(asyncio.create_task(self._keep_status()))
        if self._show_steps:
            self._tasks.append(asyncio.create_task(self._send_steps()))

    async def finish(self, title: str = "Done") -> None:
        """Close the list. Call before posting the reply, which clears the status."""
        status_task, *step_tasks = self._tasks
        status_task.cancel()
        self._stopping = True
        self._final_title = title
        self._wake.set()
        await asyncio.gather(status_task, *step_tasks, return_exceptions=True)

    def tool(self, tool_id: str, name: str) -> None:
        title = step_title(name)
        if title:
            self._add(tool_id, title, "in_progress")

    def tool_done(self, tool_id: str) -> None:
        if tool_id in self._open:
            self._set(tool_id, "complete")

    def comment(self, text: str) -> bool:
        """Show a remark Claude made between steps.

        Returns False if it won't be shown in full, so it must stay in the reply.
        """
        text = text.strip()
        if (
            not self._show_steps or not text or "\n" in text
            or len(text) > MAX_COMMENT_CHARS or len(self._titles) >= MAX_STEPS - 1
        ):
            return False
        self._add(f"comment-{len(self._titles)}", re.sub(r"[*_`]", "", text), "complete")
        return True

    def _add(self, step_id: str, title: str, status: str) -> None:
        if not self._show_steps:
            return
        if len(self._titles) >= MAX_STEPS - 1:
            self._extra += 1
            step_id, status = "more", "in_progress"
            title = f"{self._extra} more step{'s' if self._extra > 1 else ''}"
            self._titles.pop("more", None)
        self._titles[step_id] = title
        self._set(step_id, status)

    def _set(self, step_id: str, status: str) -> None:
        (self._open.discard if status == "complete" else self._open.add)(step_id)
        self._changed[step_id] = {
            "type": "task_update", "id": step_id, "title": self._titles[step_id], "status": status,
        }
        self._wake.set()

    async def _keep_status(self) -> None:
        while True:
            try:
                await self._client.assistant_threads_setStatus(
                    channel_id=self._channel, thread_ts=self._thread_ts, status=STATUS,
                )
            except Exception as exc:
                logger.warning("Couldn't set the Slack status: %s", exc)
            await asyncio.sleep(STATUS_REFRESH_SECONDS)

    async def _send_steps(self) -> None:
        deadline: float | None = None
        try:
            while True:
                timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout)
                except asyncio.TimeoutError:
                    await self._stop_list("Still working...")
                    return
                self._wake.clear()
                if self._stopping:
                    break
                changed, self._changed = list(self._changed.values()), {}
                if self._list_ts is None:
                    resp = await self._client.chat_startStream(
                        channel=self._channel, thread_ts=self._thread_ts, task_display_mode="plan",
                        chunks=[{"type": "plan_update", "title": "Working on it"}, *changed],
                    )
                    self._list_ts = resp["ts"]
                    deadline = time.monotonic() + MAX_LIST_SECONDS
                else:
                    await self._client.chat_appendStream(
                        channel=self._channel, ts=self._list_ts, chunks=changed,
                    )
                if not self._stopping:
                    await asyncio.sleep(UPDATE_INTERVAL_SECONDS)
            if self._list_ts is not None:
                await self._stop_list(self._final_title)
        except Exception as exc:
            logger.warning("Couldn't update the Slack step list: %s", exc)
        finally:
            self._show_steps = False  # later remarks must stay in the reply

    async def _stop_list(self, title: str) -> None:
        for step_id in list(self._open):  # Slack marks open steps as failed
            self._set(step_id, "complete")
        await self._client.chat_stopStream(
            channel=self._channel, ts=self._list_ts,
            chunks=[*self._changed.values(), {"type": "plan_update", "title": title}],
        )
