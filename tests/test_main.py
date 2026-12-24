"""Tests for src.main startup."""

import json
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

for _name in (
    "slack_bolt", "slack_bolt.async_app", "slack_bolt.adapter",
    "slack_bolt.adapter.socket_mode", "slack_bolt.adapter.socket_mode.async_handler",
    "claude_agent_sdk",
):
    sys.modules.setdefault(_name, MagicMock())


@pytest.mark.parametrize("scheduler_enabled", [False, True])
async def test_startup_prunes_activity_log(activity_log_path, scheduler_enabled):
    # Imported here: at collection time it would load server modules before the
    # test files that reload them with their own SDK mocks.
    from src import main as main_module

    now = datetime.now(timezone.utc)
    activity_log_path.write_text("".join(
        json.dumps({"ts": (now - timedelta(days=d)).isoformat(), "kind": "task", "task_id": i}) + "\n"
        for d, i in ((61, "old"), (1, "recent"))
    ))
    config = MagicMock(
        log_level="INFO", scheduler_enabled=scheduler_enabled, enable_mcp=False,
        webhook_enabled=False,
    )
    with (
        patch.object(main_module, "load_config", return_value=config),
        patch.object(main_module, "ClaudeManager", return_value=AsyncMock()),
        patch.object(main_module, "create_app"),
        patch.object(main_module, "AsyncSocketModeHandler", return_value=AsyncMock()),
        patch("src.scheduler.TaskScheduler", return_value=AsyncMock()),
        patch("asyncio.get_running_loop"),  # no real signal handlers
    ):
        await main_module.main()
    content = activity_log_path.read_text()
    assert "old" not in content
    assert "recent" in content
