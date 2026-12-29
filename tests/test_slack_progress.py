"""Tests for src.slack_progress module."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from src import slack_progress
from src.slack_progress import MAX_STEPS, SlackProgress, step_title


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(slack_progress, "UPDATE_INTERVAL_SECONDS", 0)


def _make(show_steps=True):
    client = AsyncMock()
    client.chat_startStream.return_value = {"ts": "S1"}
    progress = SlackProgress(client, "D1", "1.0", show_steps)
    progress.start()
    return progress, client


def _sent(client):
    """The last title and status sent for each step, and the final list title."""
    steps, title = {}, None
    for call in client.mock_calls:
        for chunk in call.kwargs.get("chunks", []):
            if chunk["type"] == "plan_update":
                title = chunk["title"]
            else:
                steps[chunk["id"]] = (chunk["title"], chunk["status"])
    return steps, title


@pytest.mark.parametrize("name,title", [
    ("Bash", "Running a command"),
    ("mcp__gmail__gmail_list_emails", "Gmail: list emails"),
    ("mcp__google_flights__search", "Google flights: search"),
    ("mcp__sonos__sonos", "Sonos: sonos"),
    ("ToolSearch", None),
])
def test_step_title(name, title):
    assert step_title(name) == title


@pytest.mark.asyncio
async def test_steps_are_listed_then_completed():
    progress, client = _make()
    progress.tool("a", "WebSearch")
    await asyncio.sleep(0.02)
    assert _sent(client) == ({"a": ("Searching the web", "in_progress")}, "Working on it")
    progress.tool_done("a")
    assert progress.comment("Found *two* matches.") is True
    progress.tool("b", "Read")
    await asyncio.sleep(0.02)
    await progress.finish()
    steps, title = _sent(client)
    assert list(steps.values()) == [
        ("Searching the web", "complete"), ("Found two matches.", "complete"), ("Reading a file", "complete"),
    ]
    assert title == "Done"
    client.chat_startStream.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_list_without_steps():
    progress, client = _make()
    await asyncio.sleep(0.02)
    await progress.finish()
    client.assistant_threads_setStatus.assert_awaited_once()
    client.chat_startStream.assert_not_called()
    client.chat_stopStream.assert_not_called()


@pytest.mark.asyncio
async def test_remarks_that_cannot_be_shown_stay_in_the_reply():
    progress, _ = _make()
    assert progress.comment("line one\nline two") is False
    assert progress.comment("x" * 201) is False
    await progress.finish()
    hidden, _ = _make(show_steps=False)
    assert hidden.comment("Looking.") is False
    await hidden.finish()


@pytest.mark.asyncio
async def test_steps_past_slacks_limit_are_counted():
    progress, client = _make()
    for i in range(MAX_STEPS + 5):
        progress.tool(str(i), "Read")
    await asyncio.sleep(0.02)
    await progress.finish()
    steps, _ = _sent(client)
    assert len(steps) == MAX_STEPS
    assert steps["more"] == ("6 more steps", "complete")


@pytest.mark.asyncio
async def test_list_closes_before_slacks_time_limit(monkeypatch):
    monkeypatch.setattr(slack_progress, "MAX_LIST_SECONDS", 0.03)
    progress, client = _make()
    progress.tool("a", "Bash")
    await asyncio.sleep(0.1)
    assert _sent(client) == ({"a": ("Running a command", "complete")}, "Still working...")
    assert progress.comment("Nearly there.") is False
    await progress.finish()
    client.chat_stopStream.assert_awaited_once()


@pytest.mark.asyncio
async def test_status_is_refreshed(monkeypatch):
    monkeypatch.setattr(slack_progress, "STATUS_REFRESH_SECONDS", 0.01)
    progress, client = _make()
    await asyncio.sleep(0.1)
    await progress.finish()
    count = client.assistant_threads_setStatus.await_count
    assert count > 2
    await asyncio.sleep(0.05)
    assert client.assistant_threads_setStatus.await_count == count


@pytest.mark.asyncio
async def test_slack_errors_are_not_raised():
    progress, client = _make()
    client.assistant_threads_setStatus.side_effect = RuntimeError("no")
    client.chat_startStream.side_effect = RuntimeError("no")
    progress.tool("a", "Bash")
    await asyncio.sleep(0.02)
    assert progress.comment("Looking.") is False
    await progress.finish()
