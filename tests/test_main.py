"""Tests for the shutdown order in src.main."""

import sys
from unittest.mock import AsyncMock, MagicMock, patch

# main only wires these together; stub them for this import so later test
# modules still import the real ones.
_STUBBED = (
    "slack_bolt", "slack_bolt.adapter", "slack_bolt.adapter.socket_mode",
    "slack_bolt.adapter.socket_mode.async_handler",
    "src.claude_client", "src.config", "src.rate_limiter", "src.slack_app",
)
with patch.dict(sys.modules, {name: MagicMock() for name in _STUBBED}):
    from src import main


async def test_captures_finish_before_anything_slow_is_stopped():
    """Stopping the scheduler waits for running tasks, which can use up the grace period."""
    calls = MagicMock()
    manager, scheduler, webhook, handler = (AsyncMock() for _ in range(4))
    calls.attach_mock(manager.finish_captures, "captures")
    calls.attach_mock(webhook.cleanup, "webhook")
    calls.attach_mock(scheduler.stop, "scheduler")
    calls.attach_mock(manager.stop, "manager")
    calls.attach_mock(handler.close_async, "handler")
    await main._shutdown(manager, scheduler, webhook, handler)
    assert [c[0] for c in calls.mock_calls] == ["captures", "webhook", "scheduler", "manager", "handler"]


async def test_scheduler_and_webhook_are_optional():
    manager, handler = AsyncMock(), AsyncMock()
    await main._shutdown(manager, None, None, handler)
    manager.stop.assert_awaited_once()
    handler.close_async.assert_awaited_once()
