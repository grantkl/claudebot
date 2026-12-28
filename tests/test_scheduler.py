"""Tests for src.scheduler module."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml

# Mock external modules before importing scheduler
sys.modules.setdefault("claude_agent_sdk", MagicMock())
sys.modules.setdefault("slack_bolt", MagicMock())
sys.modules.setdefault("slack_bolt.async_app", MagicMock())

# Mock slack_sdk so that patch("slack_sdk.web.async_client.AsyncWebClient") works
# without requiring aiohttp to be installed.
_mock_slack_sdk = MagicMock()
sys.modules.setdefault("slack_sdk", _mock_slack_sdk)
sys.modules.setdefault("slack_sdk.web", _mock_slack_sdk.web)
sys.modules.setdefault("slack_sdk.web.async_client", _mock_slack_sdk.web.async_client)

from src.error_utils import ClaudeUnreachableError, PartialTurnError  # noqa: E402
from src.scheduler import NOTHING_TO_REPORT, TaskDefinition, TaskScheduler, TaskState  # noqa: E402


def _mock_result(text):
    """Create a mock SendMessageResult."""
    r = MagicMock()
    r.text = text
    return r


def _make_config(**overrides):
    cfg = MagicMock()
    cfg.scheduler_concurrency = 3
    cfg.scheduler_timezone = "US/Pacific"
    cfg.superuser_ids = overrides.get("superuser_ids", {"U_SUPER"})
    cfg.authorized_user_ids = overrides.get("authorized_user_ids", set())
    return cfg


def _make_tasks_yaml(tmp_path, tasks):
    """Write tasks to a YAML file and return the path."""
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(yaml.dump({"tasks": tasks}))
    return str(tasks_file)


def _sample_task_data():
    return {
        "id": "test_task",
        "name": "Test Task",
        "prompt": "Do something",
        "interval_seconds": 300,
        "mcp_servers": ["gmail"],
        "output": "dm",
        "model": "sonnet",
        "enabled": True,
    }


def _make_scheduler(tmp_path, tasks=None, **config_overrides):
    """Create a scheduler with optional tasks written to a YAML file."""
    config = _make_config(**config_overrides)
    claude_manager = AsyncMock()
    # Superusers may schedule any registered server (same as Slack).
    claude_manager.registered_mcp_server_names = {
        "sonos", "homekit", "gmail", "calendar", "flights", "flight_watch",
        "seats_aero", "stocks", "web_search", "fb_marketplace", "memory",
        "credit_card", "scheduler", "shopping_list",
    }
    state_file = str(tmp_path / "state.json")
    if tasks is not None:
        tasks_file = _make_tasks_yaml(tmp_path, tasks)
    else:
        tasks_file = str(tmp_path / "nonexistent.yaml")
    return TaskScheduler(config, claude_manager, "xoxb-test", tasks_file, state_file)


# ---------------------------------------------------------------------------
# TestTaskLoading
# ---------------------------------------------------------------------------
class TestTaskLoading:
    def test_loads_tasks_from_yaml(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        assert "test_task" in scheduler._tasks
        task = scheduler._tasks["test_task"]
        assert task.name == "Test Task"
        assert task.prompt == "Do something"
        assert task.interval_seconds == 300

    def test_missing_yaml_file(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=None)
        assert scheduler._tasks == {}

    def test_empty_yaml(self, tmp_path):
        tasks_file = tmp_path / "tasks.yaml"
        tasks_file.write_text(yaml.dump({"other_key": "value"}))
        config = _make_config()
        claude_manager = AsyncMock()
        state_file = str(tmp_path / "state.json")
        scheduler = TaskScheduler(config, claude_manager, "xoxb-test", str(tasks_file), state_file)
        assert scheduler._tasks == {}


# ---------------------------------------------------------------------------
# TestNextRunComputation
# ---------------------------------------------------------------------------
class TestNextRunComputation:
    def test_cron_next_run(self, tmp_path):
        tasks = [{**_sample_task_data(), "cron": "0 7 * * *", "interval_seconds": None}]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        task = scheduler._tasks["test_task"]
        state = TaskState()
        next_run = scheduler._compute_next_run(task, state)
        assert next_run is not None
        # Stateless tasks schedule for the next future cron match
        assert next_run > time.time()

    def test_interval_first_run(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        task = scheduler._tasks["test_task"]
        state = TaskState()
        next_run = scheduler._compute_next_run(task, state)
        assert next_run == 0.0

    def test_interval_subsequent_run(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        task = scheduler._tasks["test_task"]
        last_run_str = "2026-03-01T10:00:00-08:00"
        state = TaskState(last_run_time=last_run_str)
        next_run = scheduler._compute_next_run(task, state)
        last_dt = datetime.fromisoformat(last_run_str)
        expected = last_dt.timestamp() + 300
        assert next_run == expected

    def test_no_schedule(self, tmp_path):
        task_data = _sample_task_data()
        task_data["interval_seconds"] = None
        task_data.pop("interval_seconds", None)
        tasks = [{
            "id": "no_sched",
            "name": "No Schedule",
            "prompt": "Nothing",
        }]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        task = scheduler._tasks["no_sched"]
        state = TaskState()
        next_run = scheduler._compute_next_run(task, state)
        assert next_run is None


# ---------------------------------------------------------------------------
# TestTaskExecution
# ---------------------------------------------------------------------------
class TestTaskExecution:
    async def test_successful_execution_sends_dm(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result("Summary of results"))

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client_instance = AsyncMock()
            MockClient.return_value = mock_client_instance

            task = scheduler._tasks["test_task"]
            await scheduler._execute_task(task)

            mock_client_instance.chat_postMessage.assert_called_once()
            call_kwargs = mock_client_instance.chat_postMessage.call_args.kwargs
            assert call_kwargs["channel"] == "U_SUPER"
            assert "Summary of results" in call_kwargs["text"]

    async def test_nothing_to_report_suppresses_dm(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(
            return_value=f"All clear. {NOTHING_TO_REPORT}"
        )

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client_instance = AsyncMock()
            MockClient.return_value = mock_client_instance

            task = scheduler._tasks["test_task"]
            await scheduler._execute_task(task)

            mock_client_instance.chat_postMessage.assert_not_called()

    async def test_silent_output_suppresses_dm(self, tmp_path):
        task_data = _sample_task_data()
        task_data["output"] = "silent"
        tasks = [task_data]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result("Some results"))

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client_instance = AsyncMock()
            MockClient.return_value = mock_client_instance

            task = scheduler._tasks["test_task"]
            await scheduler._execute_task(task)

            mock_client_instance.chat_postMessage.assert_not_called()

    async def test_session_lifecycle(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result(NOTHING_TO_REPORT))
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient"):
            task = scheduler._tasks["test_task"]
            await scheduler._execute_task(task)

        scheduler._claude_manager.remove_session.assert_called_once()
        thread_ts = scheduler._claude_manager.remove_session.call_args[0][0]
        assert thread_ts.startswith("scheduler-test_task-")

    async def test_scheduler_stripped_from_mcp_servers(self, tmp_path):
        task_data = _sample_task_data()
        task_data["mcp_servers"] = ["gmail", "scheduler"]
        tasks = [task_data]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result(NOTHING_TO_REPORT))
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient"):
            task = scheduler._tasks["test_task"]
            await scheduler._execute_task(task)

        call_kwargs = scheduler._claude_manager.send_message.call_args.kwargs
        assert call_kwargs["mcp_server_names"] == {"gmail"}

    async def test_superuser_privileges(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result(NOTHING_TO_REPORT))
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient"):
            task = scheduler._tasks["test_task"]
            await scheduler._execute_task(task)

        call_kwargs = scheduler._claude_manager.send_message.call_args.kwargs
        assert call_kwargs["authorized"] is True
        assert call_kwargs["superuser"] is True


# ---------------------------------------------------------------------------
# TestErrorHandling
# ---------------------------------------------------------------------------
class TestErrorHandling:
    async def test_failure_increments_counter(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(side_effect=RuntimeError("boom"))
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient"):
            task = scheduler._tasks["test_task"]
            await scheduler._execute_task(task)

        state = scheduler._state["test_task"]
        assert state.consecutive_failures == 1

    async def test_circuit_breaker_pauses_after_five(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(side_effect=RuntimeError("boom"))
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client_instance = AsyncMock()
            MockClient.return_value = mock_client_instance

            task = scheduler._tasks["test_task"]
            for _ in range(5):
                await scheduler._execute_task(task)

        state = scheduler._state["test_task"]
        assert state.paused is True
        assert state.consecutive_failures == 5
        # Notification DM should have been sent on the 5th failure
        assert mock_client_instance.chat_postMessage.call_count >= 1
        last_call_text = mock_client_instance.chat_postMessage.call_args.kwargs["text"]
        assert "paused" in last_call_text.lower()

    async def test_session_removed_on_failure(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(side_effect=RuntimeError("boom"))
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient"):
            task = scheduler._tasks["test_task"]
            await scheduler._execute_task(task)

        scheduler._claude_manager.remove_session.assert_called_once()


# ---------------------------------------------------------------------------
# TestTaskManagement
# ---------------------------------------------------------------------------
class TestTaskManagement:
    def test_add_task(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=[])
        new_task = scheduler.add_task(_sample_task_data())
        assert new_task.id == "test_task"
        assert "test_task" in scheduler._tasks

    def test_remove_task(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=[_sample_task_data()])
        assert scheduler.remove_task("test_task") is True
        assert "test_task" not in scheduler._tasks

    def test_remove_nonexistent_task_returns_false(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=[])
        assert scheduler.remove_task("nonexistent") is False

    def test_update_task(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=[_sample_task_data()])
        result = scheduler.update_task("test_task", {"name": "Updated Name"})
        assert result is True
        assert scheduler._tasks["test_task"].name == "Updated Name"

    def test_pause_task(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=[_sample_task_data()])
        assert scheduler.pause_task("test_task") is True
        state = scheduler._state["test_task"]
        assert state.paused is True

    def test_resume_task_resets_failures(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=[_sample_task_data()])
        scheduler._state["test_task"] = TaskState(paused=True, consecutive_failures=3)
        assert scheduler.resume_task("test_task") is True
        state = scheduler._state["test_task"]
        assert state.paused is False
        assert state.consecutive_failures == 0

    def test_list_tasks(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=[_sample_task_data()])
        result = scheduler.list_tasks()
        assert len(result) == 1
        assert result[0]["id"] == "test_task"
        assert result[0]["name"] == "Test Task"


# ---------------------------------------------------------------------------
# TestStatePersistence
# ---------------------------------------------------------------------------
class TestStatePersistence:
    def test_save_and_load_state(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)

        # Modify state
        scheduler._state["test_task"] = TaskState(
            last_run_time="2026-03-01T10:00:00-08:00",
            consecutive_failures=2,
            paused=True,
        )
        scheduler._save_state()

        # Create new scheduler that loads the same state file
        config = _make_config()
        claude_manager = AsyncMock()
        tasks_file = _make_tasks_yaml(tmp_path, tasks)
        state_file = str(tmp_path / "state.json")
        scheduler2 = TaskScheduler(config, claude_manager, "xoxb-test", tasks_file, state_file)

        state = scheduler2._state["test_task"]
        assert state.last_run_time == "2026-03-01T10:00:00-08:00"
        assert state.consecutive_failures == 2
        assert state.paused is True


# ---------------------------------------------------------------------------
# TestTaskOwnership
# ---------------------------------------------------------------------------
class TestTaskOwnership:
    def test_created_by_loads_from_yaml(self, tmp_path):
        task_data = {**_sample_task_data(), "created_by": "U_OWNER"}
        scheduler = _make_scheduler(tmp_path, tasks=[task_data])
        assert scheduler._tasks["test_task"].created_by == "U_OWNER"

    def test_created_by_saves_to_yaml(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=[], superuser_ids={"U_OWNER"})
        task_data = {**_sample_task_data(), "created_by": "U_OWNER"}
        scheduler.add_task(task_data)
        with open(scheduler._tasks_file) as f:
            saved = yaml.safe_load(f)
        assert saved["tasks"][0]["created_by"] == "U_OWNER"

    def test_created_by_none_not_written_to_yaml(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=[])
        task_data = _sample_task_data()
        # Ensure no created_by key
        task_data.pop("created_by", None)
        scheduler.add_task(task_data)
        with open(scheduler._tasks_file) as f:
            saved = yaml.safe_load(f)
        assert "created_by" not in saved["tasks"][0]

    async def test_send_dm_targets_owner(self, tmp_path):
        scheduler = _make_scheduler(tmp_path, tasks=[])
        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client_instance = AsyncMock()
            MockClient.return_value = mock_client_instance
            await scheduler._send_dm("test message", "Test Task", user_id="UOWNER")
        mock_client_instance.chat_postMessage.assert_called_once()
        call_kwargs = mock_client_instance.chat_postMessage.call_args.kwargs
        assert call_kwargs["channel"] == "UOWNER"

    async def test_send_dm_broadcasts_without_owner(self, tmp_path):
        scheduler = _make_scheduler(
            tmp_path, tasks=[], superuser_ids={"U_S1", "U_S2"},
        )
        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client_instance = AsyncMock()
            MockClient.return_value = mock_client_instance
            await scheduler._send_dm("test message", "Test Task")
        assert mock_client_instance.chat_postMessage.call_count == 2
        channels = {
            c.kwargs["channel"]
            for c in mock_client_instance.chat_postMessage.call_args_list
        }
        assert channels == {"U_S1", "U_S2"}

    @pytest.mark.parametrize("failing,delivered", [
        (set(), True), ({"U_S1"}, True), ({"U_S1", "U_S2"}, False),
    ])
    async def test_send_dm_reports_delivery(self, tmp_path, failing, delivered):
        """Delivered means at least one recipient got it."""
        async def post(channel, **kwargs):
            if channel in failing:
                raise RuntimeError("channel_not_found")

        scheduler = _make_scheduler(tmp_path, tasks=[], superuser_ids={"U_S1", "U_S2"})
        client = MagicMock(chat_postMessage=AsyncMock(side_effect=post))
        with patch("slack_sdk.web.async_client.AsyncWebClient", return_value=client):
            assert await scheduler._send_dm("test message", "Test Task") is delivered
        assert client.chat_postMessage.await_count == 2

    async def test_execute_task_superuser_creator(self, tmp_path):
        task_data = {**_sample_task_data(), "created_by": "U_SUPER"}
        scheduler = _make_scheduler(
            tmp_path, tasks=[task_data], superuser_ids={"U_SUPER"},
        )
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result(NOTHING_TO_REPORT))
        scheduler._claude_manager.remove_session = AsyncMock()
        with patch("slack_sdk.web.async_client.AsyncWebClient"):
            await scheduler._execute_task(scheduler._tasks["test_task"])
        call_kwargs = scheduler._claude_manager.send_message.call_args.kwargs
        assert call_kwargs["superuser"] is True
        assert call_kwargs["authorized"] is True

    async def test_execute_task_authorized_creator(self, tmp_path):
        task_data = {**_sample_task_data(), "created_by": "U_AUTH", "mcp_servers": ["sonos"]}
        scheduler = _make_scheduler(
            tmp_path, tasks=[task_data],
            superuser_ids={"U_SUPER"}, authorized_user_ids={"U_AUTH"},
        )
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result(NOTHING_TO_REPORT))
        scheduler._claude_manager.remove_session = AsyncMock()
        with patch("slack_sdk.web.async_client.AsyncWebClient"):
            await scheduler._execute_task(scheduler._tasks["test_task"])
        call_kwargs = scheduler._claude_manager.send_message.call_args.kwargs
        assert call_kwargs["authorized"] is True
        assert call_kwargs["superuser"] is False

    async def test_execute_task_legacy_no_creator(self, tmp_path):
        task_data = _sample_task_data()
        task_data.pop("created_by", None)
        scheduler = _make_scheduler(tmp_path, tasks=[task_data])
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result(NOTHING_TO_REPORT))
        scheduler._claude_manager.remove_session = AsyncMock()
        with patch("slack_sdk.web.async_client.AsyncWebClient"):
            await scheduler._execute_task(scheduler._tasks["test_task"])
        call_kwargs = scheduler._claude_manager.send_message.call_args.kwargs
        assert call_kwargs["superuser"] is True
        assert call_kwargs["authorized"] is True

    def test_validate_mcp_rejects_gmail_for_authorized(self, tmp_path):
        scheduler = _make_scheduler(
            tmp_path, tasks=[],
            superuser_ids={"U_SUPER"}, authorized_user_ids={"U_AUTH"},
        )
        with pytest.raises(ValueError, match="not allowed"):
            scheduler.add_task({
                "id": "bad_task",
                "name": "Bad Task",
                "prompt": "Do something",
                "mcp_servers": ["gmail"],
                "created_by": "U_AUTH",
            })

    def test_validate_mcp_allows_gmail_for_superuser(self, tmp_path):
        scheduler = _make_scheduler(
            tmp_path, tasks=[],
            superuser_ids={"U_SUPER"}, authorized_user_ids={"U_AUTH"},
        )
        task = scheduler.add_task({
            "id": "good_task",
            "name": "Good Task",
            "prompt": "Do something",
            "mcp_servers": ["gmail"],
            "created_by": "U_SUPER",
        })
        assert task.id == "good_task"
        assert task.created_by == "U_SUPER"

    async def test_circuit_breaker_dms_owner(self, tmp_path):
        task_data = {**_sample_task_data(), "created_by": "UOWNER"}
        scheduler = _make_scheduler(tmp_path, tasks=[task_data])
        scheduler._claude_manager.send_message = AsyncMock(side_effect=RuntimeError("boom"))
        scheduler._claude_manager.remove_session = AsyncMock()
        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client_instance = AsyncMock()
            MockClient.return_value = mock_client_instance
            task = scheduler._tasks["test_task"]
            for _ in range(5):
                await scheduler._execute_task(task)
        # Circuit breaker DM should go to the owner
        last_call_kwargs = mock_client_instance.chat_postMessage.call_args.kwargs
        assert last_call_kwargs["channel"] == "UOWNER"
        assert "paused" in last_call_kwargs["text"].lower()

    def test_list_tasks_includes_created_by(self, tmp_path):
        task_data = {**_sample_task_data(), "created_by": "U_OWNER"}
        scheduler = _make_scheduler(tmp_path, tasks=[task_data])
        result = scheduler.list_tasks()
        assert result[0]["created_by"] == "U_OWNER"

    def test_get_task_includes_created_by(self, tmp_path):
        task_data = {**_sample_task_data(), "created_by": "U_OWNER"}
        scheduler = _make_scheduler(tmp_path, tasks=[task_data])
        result = scheduler.get_task("test_task")
        assert result["created_by"] == "U_OWNER"


# ---------------------------------------------------------------------------
# Tier enforcement at execution time (filesystem block, owner identity)
# ---------------------------------------------------------------------------
_FS_TOOLS = ["Bash", "Read", "Edit", "Write", "Glob", "Grep"]


class TestTaskExecutionTier:
    async def _run(self, tmp_path, created_by, **cfg):
        task_data = {**_sample_task_data(), "mcp_servers": ["sonos"]}
        if created_by is not None:
            task_data["created_by"] = created_by
        scheduler = _make_scheduler(tmp_path, tasks=[task_data], **cfg)
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result(NOTHING_TO_REPORT))
        scheduler._claude_manager.remove_session = AsyncMock()
        with patch("slack_sdk.web.async_client.AsyncWebClient"):
            await scheduler._execute_task(scheduler._tasks["test_task"])
        return scheduler._claude_manager.send_message.call_args.kwargs

    async def test_authorized_owner_task_blocks_filesystem_tools(self, tmp_path):
        kwargs = await self._run(
            tmp_path, "U_AUTH", superuser_ids={"U_SUPER"}, authorized_user_ids={"U_AUTH"},
        )
        assert kwargs["disallowed_tools"] == _FS_TOOLS

    async def test_unknown_owner_task_blocks_filesystem_tools(self, tmp_path):
        kwargs = await self._run(tmp_path, "U_STRANGER", superuser_ids={"U_SUPER"})
        assert kwargs["disallowed_tools"] == _FS_TOOLS

    async def test_superuser_owner_task_keeps_filesystem_tools(self, tmp_path):
        kwargs = await self._run(tmp_path, "U_SUPER", superuser_ids={"U_SUPER"})
        assert kwargs.get("disallowed_tools") is None

    async def test_task_runs_as_its_owner(self, tmp_path):
        kwargs = await self._run(
            tmp_path, "U_AUTH", superuser_ids={"U_SUPER"}, authorized_user_ids={"U_AUTH"},
        )
        assert kwargs["user_id"] == "U_AUTH"

    async def test_legacy_task_runs_without_user_identity(self, tmp_path):
        kwargs = await self._run(tmp_path, None)
        assert kwargs.get("user_id") is None
        assert kwargs["superuser"] is True


class TestAutoRecall:
    async def _run(self, tmp_path, created_by, mcp_servers):
        task_data = {**_sample_task_data(), "mcp_servers": mcp_servers, "created_by": created_by}
        scheduler = _make_scheduler(tmp_path, tasks=[task_data], authorized_user_ids={"U_AUTH"})
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result(NOTHING_TO_REPORT))
        await scheduler._execute_task(scheduler._tasks["test_task"])
        return scheduler._claude_manager.send_message.call_args.kwargs

    @pytest.mark.parametrize("created_by", ["U_AUTH", "U_SUPER"])
    async def test_owned_memory_task_recalls_but_is_never_captured(self, tmp_path, created_by):
        kwargs = await self._run(tmp_path, created_by, ["sonos", "memory"])
        assert kwargs.get("auto_recall") is True
        assert kwargs.get("typed_text") is None

    @pytest.mark.parametrize("created_by,mcp_servers", [
        (None, ["memory"]),     # legacy task: no user whose memories to recall
        ("U_AUTH", ["sonos"]),  # memory not requested
    ])
    async def test_no_recall_without_owner_or_memory(self, tmp_path, created_by, mcp_servers):
        kwargs = await self._run(tmp_path, created_by, mcp_servers)
        assert not kwargs.get("auto_recall")
        assert kwargs.get("typed_text") is None


# ---------------------------------------------------------------------------
# Scheduler tier server sets match Slack's (single source of truth)
# ---------------------------------------------------------------------------
class TestTierServerSets:
    def test_authorized_cannot_schedule_credit_card(self, tmp_path):
        scheduler = _make_scheduler(
            tmp_path, tasks=[], superuser_ids={"U_SUPER"}, authorized_user_ids={"U_AUTH"},
        )
        with pytest.raises(ValueError, match="not allowed"):
            scheduler.add_task({
                "id": "cc", "name": "CC", "prompt": "p",
                "mcp_servers": ["credit_card"], "created_by": "U_AUTH",
            })

    def test_authorized_scheduler_set_is_slack_authorized_set(self, tmp_path):
        from src.authorized_users import AUTHORIZED_MCP_SERVERS

        scheduler = _make_scheduler(
            tmp_path, tasks=[], superuser_ids={"U_SUPER"}, authorized_user_ids={"U_AUTH"},
        )
        task = scheduler.add_task({
            "id": "ok", "name": "OK", "prompt": "p",
            "mcp_servers": sorted(AUTHORIZED_MCP_SERVERS), "created_by": "U_AUTH",
        })
        assert task.created_by == "U_AUTH"

    def test_slack_authorized_set_has_no_superuser_only_servers(self):
        from src.authorized_users import AUTHORIZED_MCP_SERVERS

        assert not AUTHORIZED_MCP_SERVERS & {"gmail", "calendar", "credit_card", "webull", "deploy", "seats_aero"}


# ---------------------------------------------------------------------------
# TestParseRateLimitReset
# ---------------------------------------------------------------------------
class TestParseRateLimitReset:
    def test_parses_5am_utc(self):
        result = TaskScheduler._parse_rate_limit_reset(
            "You've hit your limit · resets 5am (UTC)"
        )
        assert result is not None
        assert result.tzinfo == timezone.utc
        assert result.hour == 5
        assert result.minute == 0

    def test_parses_11pm_utc(self):
        result = TaskScheduler._parse_rate_limit_reset(
            "You've hit your limit · resets 11pm (UTC)"
        )
        assert result is not None
        assert result.hour == 23

    def test_parses_12am_utc(self):
        result = TaskScheduler._parse_rate_limit_reset(
            "You've hit your limit · resets 12am (UTC)"
        )
        assert result is not None
        assert result.hour == 0

    def test_parses_12pm_utc(self):
        result = TaskScheduler._parse_rate_limit_reset(
            "You've hit your limit · resets 12pm (UTC)"
        )
        assert result is not None
        assert result.hour == 12

    def test_parses_minutes(self):
        result = TaskScheduler._parse_rate_limit_reset(
            "You've hit your session limit \u00b7 resets 5:30pm (UTC)"
        )
        assert result is not None
        assert (result.hour, result.minute) == (17, 30)

    def test_parses_date(self):
        """The CLI adds a date when the reset is more than 24 hours away."""
        target = (datetime.now(timezone.utc) + timedelta(days=3)).replace(
            hour=5, minute=0, second=0, microsecond=0,
        )
        for day in (f"{target:%b} {target.day}, {target.year}", f"{target:%b} {target.day}"):
            result = TaskScheduler._parse_rate_limit_reset(
                f"You've hit your weekly limit \u00b7 resets {day}, 5am (UTC)"
            )
            assert result is not None
            assert (result.month, result.day, result.hour) == (target.month, target.day, 5)
        assert TaskScheduler._parse_rate_limit_reset(
            "You've hit your weekly limit \u00b7 resets Jan 2, 2031, 5am (UTC)"
        ) == datetime(2031, 1, 2, 5, tzinfo=timezone.utc)

    def test_returns_none_for_unrelated_error(self):
        result = TaskScheduler._parse_rate_limit_reset("Connection timeout")
        assert result is None

    def test_returns_none_for_partial_match(self):
        result = TaskScheduler._parse_rate_limit_reset(
            "You've hit your limit but no reset time"
        )
        assert result is None

    def test_reset_time_in_past_rolls_to_tomorrow(self):
        # Force "now" to be after the reset hour so the result should be tomorrow
        now = datetime.now(timezone.utc)
        # Use 1 hour in the past
        past_hour = (now.hour - 1) % 24
        ampm = "am" if past_hour < 12 else "pm"
        display_hour = past_hour if past_hour <= 12 else past_hour - 12
        if display_hour == 0:
            display_hour = 12
        msg = f"resets {display_hour}{ampm} (UTC)"
        result = TaskScheduler._parse_rate_limit_reset(msg)
        assert result is not None
        assert result > now

    def test_reset_time_in_future_stays_today(self):
        now = datetime.now(timezone.utc)
        # Use 2 hours in the future
        future_hour = (now.hour + 2) % 24
        ampm = "am" if future_hour < 12 else "pm"
        display_hour = future_hour if future_hour <= 12 else future_hour - 12
        if display_hour == 0:
            display_hour = 12
        msg = f"resets {display_hour}{ampm} (UTC)"
        result = TaskScheduler._parse_rate_limit_reset(msg)
        assert result is not None
        # Should be today (within ~24 hours)
        assert result - now < timedelta(hours=24)


# ---------------------------------------------------------------------------
# TestRateLimitPauseResume
# ---------------------------------------------------------------------------
class TestRateLimitPauseResume:
    async def test_rate_limit_pauses_all_active_tasks(self, tmp_path):
        task1 = {**_sample_task_data(), "id": "task1", "name": "Task 1"}
        task2 = {**_sample_task_data(), "id": "task2", "name": "Task 2"}
        scheduler = _make_scheduler(tmp_path, tasks=[task1, task2])

        reset_utc = datetime.now(timezone.utc) + timedelta(hours=2)
        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            MockClient.return_value = AsyncMock()
            await scheduler._pause_all_for_rate_limit(reset_utc)

        assert scheduler._state["task1"].paused is True
        assert scheduler._state["task1"].rate_limit_paused is True
        assert scheduler._state["task2"].paused is True
        assert scheduler._state["task2"].rate_limit_paused is True

        # Clean up the resume task
        if scheduler._rate_limit_resume_task:
            scheduler._rate_limit_resume_task.cancel()

    async def test_rate_limit_skips_manually_paused_tasks(self, tmp_path):
        task1 = {**_sample_task_data(), "id": "task1", "name": "Task 1"}
        task2 = {**_sample_task_data(), "id": "task2", "name": "Task 2"}
        scheduler = _make_scheduler(tmp_path, tasks=[task1, task2])

        # Manually pause task1
        scheduler.pause_task("task1")

        reset_utc = datetime.now(timezone.utc) + timedelta(hours=2)
        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            MockClient.return_value = AsyncMock()
            await scheduler._pause_all_for_rate_limit(reset_utc)

        # task1 was already paused — should NOT be marked rate_limit_paused
        assert scheduler._state["task1"].paused is True
        assert scheduler._state["task1"].rate_limit_paused is False
        # task2 should be rate-limit paused
        assert scheduler._state["task2"].paused is True
        assert scheduler._state["task2"].rate_limit_paused is True

        if scheduler._rate_limit_resume_task:
            scheduler._rate_limit_resume_task.cancel()

    async def test_rate_limit_skips_disabled_tasks(self, tmp_path):
        task1 = {**_sample_task_data(), "id": "task1", "name": "Task 1", "enabled": False}
        task2 = {**_sample_task_data(), "id": "task2", "name": "Task 2"}
        scheduler = _make_scheduler(tmp_path, tasks=[task1, task2])

        reset_utc = datetime.now(timezone.utc) + timedelta(hours=2)
        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            MockClient.return_value = AsyncMock()
            await scheduler._pause_all_for_rate_limit(reset_utc)

        # task1 is disabled — should not be touched
        assert scheduler._state.get("task1", TaskState()).rate_limit_paused is False
        # task2 should be paused
        assert scheduler._state["task2"].rate_limit_paused is True

        if scheduler._rate_limit_resume_task:
            scheduler._rate_limit_resume_task.cancel()

    async def test_rate_limit_sends_dm_alert(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)

        reset_utc = datetime.now(timezone.utc) + timedelta(hours=2)
        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client = AsyncMock()
            MockClient.return_value = mock_client
            await scheduler._pause_all_for_rate_limit(reset_utc)

        mock_client.chat_postMessage.assert_called_once()
        text = mock_client.chat_postMessage.call_args.kwargs["text"]
        assert "rate limit" in text.lower()

        if scheduler._rate_limit_resume_task:
            scheduler._rate_limit_resume_task.cancel()

    async def test_rate_limit_schedules_resume_task(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)

        reset_utc = datetime.now(timezone.utc) + timedelta(hours=2)
        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            MockClient.return_value = AsyncMock()
            await scheduler._pause_all_for_rate_limit(reset_utc)

        assert scheduler._rate_limit_resume_task is not None
        assert not scheduler._rate_limit_resume_task.done()

        scheduler._rate_limit_resume_task.cancel()

    async def test_rate_limit_in_response_body_triggers_pause(self, tmp_path):
        """Claude CLI returns plan-limit text as a successful response, not an
        exception. The scheduler must still detect it and pause."""
        task1 = {**_sample_task_data(), "id": "task1", "name": "Task 1"}
        task2 = {**_sample_task_data(), "id": "task2", "name": "Task 2"}
        scheduler = _make_scheduler(tmp_path, tasks=[task1, task2])
        scheduler._claude_manager.send_message = AsyncMock(
            return_value=_mock_result("You've hit your limit · resets 5am (UTC)")
        )
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client = AsyncMock()
            MockClient.return_value = mock_client
            await scheduler._execute_task(scheduler._tasks["task1"])

        assert scheduler._state["task1"].rate_limit_paused is True
        assert scheduler._state["task2"].rate_limit_paused is True
        # The rate-limit text must NOT have been DM'd as a task result —
        # only the single rate-limit alert should go out.
        dm_texts = [c.kwargs["text"] for c in mock_client.chat_postMessage.call_args_list]
        assert not any("hit your limit" in t.lower() for t in dm_texts)
        assert any("rate limit" in t.lower() for t in dm_texts)

        if scheduler._rate_limit_resume_task:
            scheduler._rate_limit_resume_task.cancel()

    async def test_duplicate_pause_is_idempotent(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)

        reset_utc = datetime.now(timezone.utc) + timedelta(hours=2)
        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            MockClient.return_value = AsyncMock()
            await scheduler._pause_all_for_rate_limit(reset_utc)
            first_task = scheduler._rate_limit_resume_task
            # Second call should be a no-op
            await scheduler._pause_all_for_rate_limit(reset_utc)
            assert scheduler._rate_limit_resume_task is first_task

        scheduler._rate_limit_resume_task.cancel()

    async def test_resume_after_clears_rate_limit_paused(self, tmp_path):
        task1 = {**_sample_task_data(), "id": "task1", "name": "Task 1"}
        task2 = {**_sample_task_data(), "id": "task2", "name": "Task 2"}
        scheduler = _make_scheduler(tmp_path, tasks=[task1, task2])

        # Manually set rate_limit_paused state
        scheduler._state["task1"] = TaskState(paused=True, rate_limit_paused=True)
        scheduler._state["task2"] = TaskState(paused=True, rate_limit_paused=True)

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            MockClient.return_value = AsyncMock()
            # Use 0 sleep to resume immediately
            await scheduler._rate_limit_resume_after(0)

        assert scheduler._state["task1"].paused is False
        assert scheduler._state["task1"].rate_limit_paused is False
        assert scheduler._state["task1"].consecutive_failures == 0
        assert scheduler._state["task2"].paused is False
        assert scheduler._state["task2"].rate_limit_paused is False

    async def test_resume_does_not_unset_manual_pause(self, tmp_path):
        task1 = {**_sample_task_data(), "id": "task1", "name": "Task 1"}
        task2 = {**_sample_task_data(), "id": "task2", "name": "Task 2"}
        scheduler = _make_scheduler(tmp_path, tasks=[task1, task2])

        # task1 manually paused, task2 rate-limit paused
        scheduler._state["task1"] = TaskState(paused=True, rate_limit_paused=False)
        scheduler._state["task2"] = TaskState(paused=True, rate_limit_paused=True)

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            MockClient.return_value = AsyncMock()
            await scheduler._rate_limit_resume_after(0)

        # task1 should still be paused (manual)
        assert scheduler._state["task1"].paused is True
        # task2 should be resumed
        assert scheduler._state["task2"].paused is False

    async def test_resume_sends_dm(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._state["test_task"] = TaskState(paused=True, rate_limit_paused=True)

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client = AsyncMock()
            MockClient.return_value = mock_client
            await scheduler._rate_limit_resume_after(0)

        mock_client.chat_postMessage.assert_called_once()
        text = mock_client.chat_postMessage.call_args.kwargs["text"]
        assert "resumed" in text.lower()

    async def test_manual_resume_clears_rate_limit_paused(self, tmp_path):
        """resume_task() must clear rate_limit_paused so the pending auto-resume
        timer doesn't later spuriously announce the task as resumed."""
        task1 = {**_sample_task_data(), "id": "task1", "name": "Task 1"}
        scheduler = _make_scheduler(tmp_path, tasks=[task1])

        # Simulate rate-limit paused state
        scheduler._state["task1"] = TaskState(paused=True, rate_limit_paused=True)

        scheduler.resume_task("task1")

        assert scheduler._state["task1"].paused is False
        assert scheduler._state["task1"].rate_limit_paused is False

    async def test_resume_after_does_not_announce_already_resumed(self, tmp_path):
        """If the user manually resumed a rate-limit-paused task before the
        auto-resume fires, the auto-resume must NOT announce it as 'resumed' —
        it's already running. The stale flag should be cleared silently."""
        task1 = {**_sample_task_data(), "id": "task1", "name": "Task 1"}
        task2 = {**_sample_task_data(), "id": "task2", "name": "Task 2"}
        scheduler = _make_scheduler(tmp_path, tasks=[task1, task2])

        # task1: user already manually resumed (paused=False) but the flag
        # wasn't cleared — simulates the pre-fix bug scenario, or any path
        # that leaves the flag stale.
        scheduler._state["task1"] = TaskState(paused=False, rate_limit_paused=True)
        # task2: genuinely still rate-limit paused
        scheduler._state["task2"] = TaskState(paused=True, rate_limit_paused=True)

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client = AsyncMock()
            MockClient.return_value = mock_client
            await scheduler._rate_limit_resume_after(0)

        # task1's stale flag should be cleared
        assert scheduler._state["task1"].rate_limit_paused is False
        assert scheduler._state["task1"].paused is False
        # task2 should have been resumed
        assert scheduler._state["task2"].paused is False
        assert scheduler._state["task2"].rate_limit_paused is False

        # DM should only mention task2 — not task1
        mock_client.chat_postMessage.assert_called_once()
        text = mock_client.chat_postMessage.call_args.kwargs["text"]
        assert "Task 2" in text
        assert "Task 1" not in text
        assert "1 tasks" in text  # count reflects only genuinely resumed

    async def test_resume_after_no_dm_if_all_already_resumed(self, tmp_path):
        """If every rate-limit-paused task was already manually resumed,
        no DM should be sent at all."""
        task1 = {**_sample_task_data(), "id": "task1", "name": "Task 1"}
        scheduler = _make_scheduler(tmp_path, tasks=[task1])

        # Stale flag only; user already resumed
        scheduler._state["task1"] = TaskState(paused=False, rate_limit_paused=True)

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            mock_client = AsyncMock()
            MockClient.return_value = mock_client
            await scheduler._rate_limit_resume_after(0)

        assert scheduler._state["task1"].rate_limit_paused is False
        mock_client.chat_postMessage.assert_not_called()


# ---------------------------------------------------------------------------
# TestRateLimitInExecuteTask
# ---------------------------------------------------------------------------
class TestRateLimitInExecuteTask:
    async def test_rate_limit_error_pauses_all_tasks(self, tmp_path):
        task1 = {**_sample_task_data(), "id": "task1", "name": "Task 1"}
        task2 = {**_sample_task_data(), "id": "task2", "name": "Task 2"}
        scheduler = _make_scheduler(tmp_path, tasks=[task1, task2])
        scheduler._claude_manager.send_message = AsyncMock(
            side_effect=RuntimeError("You've hit your limit · resets 5am (UTC)")
        )
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            MockClient.return_value = AsyncMock()
            await scheduler._execute_task(scheduler._tasks["task1"])

        # Both tasks should be rate-limit paused
        assert scheduler._state["task1"].rate_limit_paused is True
        assert scheduler._state["task2"].rate_limit_paused is True

        if scheduler._rate_limit_resume_task:
            scheduler._rate_limit_resume_task.cancel()

    async def test_rate_limit_error_does_not_increment_failures(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(
            side_effect=RuntimeError("You've hit your limit · resets 5am (UTC)")
        )
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            MockClient.return_value = AsyncMock()
            await scheduler._execute_task(scheduler._tasks["test_task"])

        state = scheduler._state["test_task"]
        assert state.consecutive_failures == 0

        if scheduler._rate_limit_resume_task:
            scheduler._rate_limit_resume_task.cancel()

    async def test_unparseable_rate_limit_uses_fallback(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(
            side_effect=RuntimeError("You've hit your limit")
        )
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient") as MockClient:
            MockClient.return_value = AsyncMock()
            await scheduler._execute_task(scheduler._tasks["test_task"])

        # Should still be rate-limit paused (fallback 1-hour)
        assert scheduler._state["test_task"].rate_limit_paused is True
        assert scheduler._rate_limit_resume_task is not None

        scheduler._rate_limit_resume_task.cancel()

    async def _execute(self, tmp_path, response=None, error=None):
        """Run the sample task; return the scheduler and the DM texts sent."""
        scheduler = _make_scheduler(tmp_path, tasks=[_sample_task_data()])
        scheduler._claude_manager.send_message = AsyncMock(
            return_value=_mock_result(response), side_effect=error,
        )
        client = AsyncMock()
        with (
            patch("slack_sdk.web.async_client.AsyncWebClient", return_value=client),
            patch.object(
                scheduler, "_pause_all_for_rate_limit", wraps=scheduler._pause_all_for_rate_limit,
            ) as pause,
        ):
            await scheduler._execute_task(scheduler._tasks["test_task"])
        if scheduler._rate_limit_resume_task:
            scheduler._rate_limit_resume_task.cancel()
        scheduler.pause_mock = pause
        return scheduler, [c.kwargs["text"] for c in client.chat_postMessage.call_args_list]

    @pytest.mark.parametrize("response", [
        "1 new email: Your bank says you've hit your limit",
        "The flash sale resets 5am (UTC)",
    ])
    async def test_task_output_quoting_a_limit_is_delivered(self, tmp_path, response):
        scheduler, dms = await self._execute(tmp_path, response=response)
        assert scheduler._state["test_task"].paused is False
        assert len(dms) == 1
        assert response in dms[0]

    async def test_partial_turn_tool_input_does_not_pause(self, tmp_path):
        from src.error_utils import PartialTurnError

        scheduler, _ = await self._execute(tmp_path, error=PartialTurnError([
            "WebSearch({'q': \"You've hit your limit \u00b7 resets 5am (UTC)\"})",
        ]))
        state = scheduler._state["test_task"]
        assert state.rate_limit_paused is False
        assert state.consecutive_failures == 1

    async def test_partial_turn_caused_by_limit_pauses(self, tmp_path):
        from src.error_utils import PartialTurnError

        error = PartialTurnError(["WebSearch({})"])
        error.__cause__ = RuntimeError("You've hit your limit \u00b7 resets 5am (UTC)")
        scheduler, _ = await self._execute(tmp_path, error=error)
        assert scheduler._state["test_task"].rate_limit_paused is True
        assert scheduler._state["test_task"].consecutive_failures == 0
        assert scheduler.pause_mock.await_args.args[0].hour == 5

    @pytest.mark.parametrize("as_error", [False, True])
    async def test_unparseable_reset_time_pauses_for_an_hour(self, tmp_path, as_error):
        notice = "You've hit your session limit \u00b7 resets 5am (America/Los_Angeles)"
        before = datetime.now(timezone.utc)
        scheduler, _ = await self._execute(
            tmp_path, **({"error": RuntimeError(notice)} if as_error else {"response": notice}),
        )
        assert scheduler._state["test_task"].rate_limit_paused is True
        delay = scheduler.pause_mock.await_args.args[0] - before
        assert timedelta(minutes=59) < delay < timedelta(minutes=61)

    async def test_non_rate_limit_error_increments_failures(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._claude_manager.send_message = AsyncMock(
            side_effect=RuntimeError("Connection refused")
        )
        scheduler._claude_manager.remove_session = AsyncMock()

        with patch("slack_sdk.web.async_client.AsyncWebClient"):
            await scheduler._execute_task(scheduler._tasks["test_task"])

        state = scheduler._state["test_task"]
        assert state.consecutive_failures == 1
        assert state.rate_limit_paused is False


# ---------------------------------------------------------------------------
# TestRateLimitStatePersistence
# ---------------------------------------------------------------------------
class TestRateLimitStatePersistence:
    def test_rate_limit_paused_persisted_in_state(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._state["test_task"] = TaskState(
            paused=True, rate_limit_paused=True
        )
        scheduler._save_state()

        # Load state in a new scheduler
        config = _make_config()
        tasks_file = _make_tasks_yaml(tmp_path, tasks)
        state_file = str(tmp_path / "state.json")
        scheduler2 = TaskScheduler(
            config, AsyncMock(), "xoxb-test", tasks_file, state_file
        )

        state = scheduler2._state["test_task"]
        assert state.paused is True
        assert state.rate_limit_paused is True

    def test_list_tasks_includes_rate_limit_paused(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._state["test_task"] = TaskState(
            paused=True, rate_limit_paused=True
        )
        result = scheduler.list_tasks()
        assert result[0]["rate_limit_paused"] is True

    @pytest.mark.parametrize("cron", ["nope", "99 * * * *", "0 0 31 2 *", 5])
    def test_list_tasks_survives_invalid_cron(self, tmp_path, cron):
        good = _sample_task_data()
        bad = {**good, "id": "bad", "cron": cron}
        listed = {t["id"]: t for t in _make_scheduler(tmp_path, tasks=[bad, good]).list_tasks()}
        assert listed["bad"]["next_run"] is None
        assert listed["bad"]["schedule_error"]
        assert listed["test_task"]["next_run"] is not None
        assert listed["test_task"]["schedule_error"] is None

    def test_get_task_includes_rate_limit_paused(self, tmp_path):
        tasks = [_sample_task_data()]
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._state["test_task"] = TaskState(
            paused=True, rate_limit_paused=True
        )
        result = scheduler.get_task("test_task")
        assert result["rate_limit_paused"] is True


# ---------------------------------------------------------------------------
# TestActivityRecording
# ---------------------------------------------------------------------------
class TestActivityRecording:
    async def _execute(self, tmp_path, runs=1, response=None, error=None, **task_overrides):
        """Run the sample task and return the scheduler."""
        task = {**_sample_task_data(), "prompt": "SECRET_PROMPT", **task_overrides}
        scheduler = _make_scheduler(tmp_path, tasks=[task])
        scheduler._claude_manager.send_message = AsyncMock(
            return_value=_mock_result(response), side_effect=error,
        )
        with patch("slack_sdk.web.async_client.AsyncWebClient", return_value=AsyncMock()):
            for _ in range(runs):
                await scheduler._execute_task(scheduler._tasks["test_task"])
        if scheduler._rate_limit_resume_task:
            scheduler._rate_limit_resume_task.cancel()
        return scheduler

    def _entries(self, path):
        assert path.exists(), "no activity recorded"
        return [json.loads(line) for line in path.read_text().splitlines()]

    @pytest.mark.parametrize("output,response,outcome", [
        ("dm", "SECRET_RESPONSE", "reported"),
        ("dm", f"SECRET_RESPONSE {NOTHING_TO_REPORT}", "nothing_to_report"),
        ("silent", "SECRET_RESPONSE", "silent"),
        ("silent", NOTHING_TO_REPORT, "silent"),
        ("dm", "SECRET_RESPONSE.You've hit your limit · resets 5am (UTC)", "rate_limited"),
    ])
    async def test_outcome_without_prompt_or_response(
        self, tmp_path, activity_log_path, output, response, outcome,
    ):
        await self._execute(tmp_path, response=response, output=output)
        [entry] = self._entries(activity_log_path)
        assert entry["kind"] == "task"
        assert entry["task_id"] == "test_task"
        assert entry["outcome"] == outcome
        assert entry["duration_s"] >= 0
        assert "error" not in entry
        assert "SECRET" not in activity_log_path.read_text()

    async def test_undelivered_dm_is_delivery_failed(self, tmp_path, activity_log_path):
        scheduler = _make_scheduler(tmp_path, tasks=[{**_sample_task_data(), "created_by": "U1"}])
        scheduler._state["test_task"] = TaskState(consecutive_failures=3)
        scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result("news"))
        client = AsyncMock()
        client.chat_postMessage = AsyncMock(side_effect=RuntimeError("channel_not_found"))
        with patch("slack_sdk.web.async_client.AsyncWebClient", return_value=client):
            await scheduler._execute_task(scheduler._tasks["test_task"])
        [entry] = self._entries(activity_log_path)
        assert entry["outcome"] == "delivery_failed"
        # The run itself still counts as a success: no retry, pause or failure count.
        client.chat_postMessage.assert_awaited_once()
        state = scheduler._state["test_task"]
        assert (state.consecutive_failures, state.paused) == (0, False)
        assert state.last_run_time is not None

    async def test_failure_records_category_and_error(self, tmp_path, activity_log_path):
        await self._execute(tmp_path, error=ConnectionError("bridge unreachable"))
        [entry] = self._entries(activity_log_path)
        assert entry["outcome"] == "failed"
        assert entry["error_category"] == "network_error"
        assert "bridge unreachable" in entry["error"]
        assert entry["duration_s"] >= 0
        assert "SECRET" not in activity_log_path.read_text()

    async def test_error_is_truncated(self, tmp_path, activity_log_path):
        await self._execute(tmp_path, error=RuntimeError("x" * 1000))
        [entry] = self._entries(activity_log_path)
        assert len(entry["error"]) == 300

    @pytest.mark.parametrize("tool_input", [
        "{'q': 'LEAK'}",
        "{'q': 'LEAK) Bash(LEAK, LEAK_FN(LEAK), Read({LEAK'}",
        "{'q': 'LEAK), mcp__leak__tool({}), LEAK: LEAK",  # cut off at 200 chars
        "{'q': 'LEAK\\n), LEAK_FN(\n LEAK'}",
    ])
    async def test_partial_turn_error_records_only_tool_names(
        self, tmp_path, activity_log_path, tool_input,
    ):
        from src.error_utils import PartialTurnError

        error = PartialTurnError([
            f"mcp__gmail__gmail_search({tool_input})", f"WebSearch({tool_input})",
        ])
        error.__cause__ = RuntimeError("LEAK from cause")
        await self._execute(tmp_path, error=error)
        [entry] = self._entries(activity_log_path)
        assert entry["outcome"] == "failed"
        assert entry["error_category"] == "partial_completion"
        assert "mcp__gmail__gmail_search" in entry["error"]
        assert "WebSearch" in entry["error"]
        assert "leak" not in activity_log_path.read_text().lower()
        for fragment in ("Bash", "Read", "{", "'q'"):
            assert fragment not in entry["error"]

    async def test_partial_turn_error_is_truncated(self, tmp_path, activity_log_path):
        from src.error_utils import PartialTurnError

        await self._execute(tmp_path, error=PartialTurnError(["WebSearch({'q': 'LEAK'})"] * 100))
        [entry] = self._entries(activity_log_path)
        assert "WebSearch" in entry["error"]
        assert len(entry["error"]) <= 300
        assert "LEAK" not in entry["error"]

    async def test_rate_limit_exception_is_rate_limited(self, tmp_path, activity_log_path):
        await self._execute(tmp_path, error=RuntimeError("You've hit your limit · resets 5am (UTC)"))
        [entry] = self._entries(activity_log_path)
        assert entry["outcome"] == "rate_limited"
        assert "error" not in entry

    async def test_one_entry_per_run_including_circuit_breaker(self, tmp_path, activity_log_path):
        scheduler = await self._execute(tmp_path, runs=5, error=RuntimeError("boom"))
        assert scheduler._state["test_task"].paused is True
        assert [e["outcome"] for e in self._entries(activity_log_path)] == ["failed"] * 5

    async def test_duration_covers_the_claude_turn(self, tmp_path, activity_log_path):
        async def slow(*args, **kwargs):
            await asyncio.sleep(0.2)
            return _mock_result("done")

        await self._execute(tmp_path, error=slow)
        [entry] = self._entries(activity_log_path)
        assert 0.1 <= entry["duration_s"] < 10

    async def test_logging_failure_does_not_break_task(self, tmp_path, monkeypatch, caplog):
        blocker = tmp_path / "file"
        blocker.write_text("")
        monkeypatch.setattr("src.activity_log.ACTIVITY_LOG_PATH", blocker / "activity.jsonl")
        with caplog.at_level("WARNING"):
            scheduler = await self._execute(tmp_path, response="done")
        assert any(r.name == "src.activity_log" for r in caplog.records)
        assert scheduler._state["test_task"].consecutive_failures == 0
        assert scheduler._state["test_task"].last_run_time is not None
        scheduler._claude_manager.remove_session.assert_awaited_once()


# ---------------------------------------------------------------------------
# self_review is superuser-only
# ---------------------------------------------------------------------------
class TestSelfReviewTier:
    def _scheduler(self, tmp_path, tasks=()):
        scheduler = _make_scheduler(
            tmp_path, tasks=list(tasks), superuser_ids={"U_SUPER"}, authorized_user_ids={"U_AUTH"},
        )
        scheduler._claude_manager.registered_mcp_server_names.add("self_review")
        return scheduler

    @pytest.mark.parametrize("owner", ["U_AUTH", "U_STRANGER"])
    def test_non_superuser_cannot_add_task_with_self_review(self, tmp_path, owner):
        scheduler = self._scheduler(tmp_path)
        with pytest.raises(ValueError, match="not allowed.*self_review"):
            scheduler.add_task({
                "id": "sr", "name": "SR", "prompt": "p",
                "mcp_servers": ["self_review"], "created_by": owner,
            })
        assert "sr" not in scheduler._tasks

    def test_authorized_task_cannot_be_updated_to_self_review(self, tmp_path):
        task = {**_sample_task_data(), "mcp_servers": ["sonos"], "created_by": "U_AUTH"}
        scheduler = self._scheduler(tmp_path, [task])
        with pytest.raises(ValueError, match="not allowed.*self_review"):
            scheduler.update_task("test_task", {"mcp_servers": ["self_review"]})
        assert scheduler._tasks["test_task"].mcp_servers == ["sonos"]

    def test_superuser_can_add_task_with_self_review(self, tmp_path):
        task = self._scheduler(tmp_path).add_task({
            "id": "sr", "name": "SR", "prompt": "p",
            "mcp_servers": ["self_review"], "created_by": "U_SUPER",
        })
        assert task.mcp_servers == ["self_review"]


# ---------------------------------------------------------------------------
# TestInvalidSchedules
# ---------------------------------------------------------------------------
class TestInvalidSchedules:
    BAD_CRONS = ["nope", "99 * * * *", "0 0 31 2 *", " ", 5, ["0 7 * * *"], b"0 7 * * *"]

    def _tasks(self, cron):
        """Two due interval tasks around one with *cron*."""
        good = _sample_task_data()
        bad = {**good, "id": "bad", "name": "Bad", "interval_seconds": None, "cron": cron}
        return [{**good, "id": "before"}, bad, {**good, "id": "after"}]

    async def _run_loop(self, scheduler, before_pass):
        """Run one loop pass per item of *before_pass* (called before the pass);
        return the ids started."""
        started = []

        async def execute(task):
            started.append(task.id)
            scheduler._executing_ids.discard(task.id)

        real_sleep = asyncio.sleep
        steps = iter(before_pass)

        async def fake_sleep(seconds):
            await real_sleep(0)  # let started tasks finish
            step = next(steps, None)
            if step is None:
                raise asyncio.CancelledError
            step()

        with (
            patch.object(scheduler, "_execute_with_semaphore", execute),
            patch("src.scheduler.asyncio.sleep", fake_sleep),
            pytest.raises(asyncio.CancelledError),
        ):
            await scheduler._scheduler_loop()
        return started

    @staticmethod
    def _errors(caplog):
        return [r for r in caplog.records if r.name == "src.scheduler" and r.levelname == "ERROR"]

    @pytest.mark.parametrize("cron", BAD_CRONS)
    async def test_bad_cron_skips_only_that_task_and_logs_once(self, tmp_path, caplog, cron):
        scheduler = _make_scheduler(tmp_path, tasks=self._tasks(cron))
        started = await self._run_loop(scheduler, [lambda: None] * 3)
        assert started == ["before", "after"] * 3
        [error] = self._errors(caplog)
        assert "bad" in error.getMessage()

    async def test_bad_interval_skips_only_that_task(self, tmp_path):
        tasks = self._tasks(None)
        tasks[1]["interval_seconds"] = "300"  # hand-edited as a string
        scheduler = _make_scheduler(tmp_path, tasks=tasks)
        scheduler._state["bad"] = TaskState(last_run_time="2026-01-01T00:00:00+0000")
        assert await self._run_loop(scheduler, [lambda: None]) == ["before", "after"]

    async def test_logs_again_when_schedule_changes(self, tmp_path, caplog):
        scheduler = _make_scheduler(tmp_path, tasks=self._tasks("nope"))

        def set_cron(cron):
            return lambda: setattr(scheduler._tasks["bad"], "cron", cron)

        await self._run_loop(scheduler, [
            set_cron("nope"), set_cron("nope"), set_cron("worse"), set_cron("worse"),
            set_cron("0 0 1 1 *"), set_cron("worse"),
        ])
        assert len(self._errors(caplog)) == 3

    @pytest.mark.parametrize("cron", BAD_CRONS)
    def test_file_with_bad_cron_loads(self, tmp_path, cron):
        scheduler = _make_scheduler(tmp_path, tasks=self._tasks(cron))
        assert list(scheduler._tasks) == ["before", "bad", "after"]
        assert scheduler.reload_tasks() == 3
        assert scheduler.list_tasks()[1]["schedule_error"]


# ---------------------------------------------------------------------------
# TestOutage
# ---------------------------------------------------------------------------
class _StopLoop(BaseException):
    """Ends the scheduler loop from a patched sleep."""


def _partial_unreachable():
    exc = PartialTurnError(["gmail_send({})"])
    exc.__cause__ = ClaudeUnreachableError("API Error: 502")
    return exc


def _outage_scheduler(tmp_path, *task_overrides):
    """A scheduler whose recovery is only run when a test calls _recover()."""
    tasks = [
        {**_sample_task_data(), "id": f"t{i}", "name": f"Task {i}", "created_by": "U_SUPER", **o}
        for i, o in enumerate(task_overrides or ({},))
    ]
    scheduler = _make_scheduler(tmp_path, tasks=tasks)
    scheduler._claude_manager.send_message = AsyncMock(return_value=_mock_result("all good"))
    return scheduler


async def _run_loop_once(scheduler):
    """Run one pass of the main loop and wait for the tasks it started."""
    with patch("src.scheduler.asyncio.sleep", AsyncMock(side_effect=[None, _StopLoop()])):
        with pytest.raises(_StopLoop):
            await scheduler._scheduler_loop()
    await asyncio.gather(*scheduler._in_flight)


async def _recover(scheduler, online=(True,)):
    """Run _recover without waiting; returns the waits it asked for."""
    sleep = AsyncMock()
    with (
        patch("src.scheduler.asyncio.sleep", sleep),
        patch.object(scheduler, "_is_online", AsyncMock(side_effect=list(online))),
    ):
        await scheduler._recover()
    return [c.args[0] for c in sleep.call_args_list]


@pytest.fixture
def slack():
    """The Slack client the scheduler DMs through."""
    client = AsyncMock()
    with patch("slack_sdk.web.async_client.AsyncWebClient", return_value=client):
        yield client


def _dms(slack):
    return [c.kwargs["text"] for c in slack.chat_postMessage.call_args_list]


class TestOutage:
    async def _fail(self, scheduler, task_id="t0", exc=None):
        """Run a task with Claude unreachable, without starting recovery."""
        ok = scheduler._claude_manager.send_message
        scheduler._claude_manager.send_message = AsyncMock(
            side_effect=exc or ClaudeUnreachableError("API Error: 502 Bad Gateway")
        )
        with patch.object(scheduler, "_recover", AsyncMock()):
            await scheduler._execute_task(scheduler._tasks[task_id])
        scheduler._claude_manager.send_message = ok

    async def test_unreachable_marks_missed_without_dm_or_failure_count(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path)
        for _ in range(6):
            await self._fail(scheduler)
        state = scheduler._state["t0"]
        assert (state.missed, state.paused, state.consecutive_failures) == (True, False, 0)
        assert state.last_run_time is None
        assert scheduler._offline_since is not None
        assert _dms(slack) == []

    async def test_ordinary_failure_does_not_go_offline(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path)
        await self._fail(scheduler, exc=RuntimeError("boom"))
        assert scheduler._offline_since is None
        assert scheduler._state["t0"].consecutive_failures == 1

    async def test_loop_holds_due_tasks_while_offline(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path)
        scheduler._offline_since = time.time()
        await _run_loop_once(scheduler)
        scheduler._claude_manager.send_message.assert_not_called()
        assert scheduler._state["t0"].missed is True

    async def test_never_run_cron_task_is_rerun_after_its_minute_passed(self, tmp_path, slack):
        far_off = (datetime.now(ZoneInfo("US/Pacific")) - timedelta(hours=2)).strftime("%M %H * * *")
        scheduler = _outage_scheduler(tmp_path, {"cron": far_off, "interval_seconds": None})
        await _run_loop_once(scheduler)
        scheduler._claude_manager.send_message.assert_not_called()  # not due by schedule
        scheduler._state["t0"] = TaskState(missed=True)
        await _run_loop_once(scheduler)
        scheduler._claude_manager.send_message.assert_called_once()
        assert scheduler._state["t0"].missed is False

    async def test_missed_survives_restart(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path)
        await self._fail(scheduler)
        reloaded = _make_scheduler(tmp_path, tasks=[{**_sample_task_data(), "id": "t0"}])
        assert reloaded._state["t0"].missed is True

    async def test_recovery_reruns_each_missed_task_once_with_one_summary(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path, {}, {}, {})
        for task_id in ("t0", "t1"):
            await self._fail(scheduler, task_id)
        scheduler._state["t2"] = TaskState(last_run_time=datetime.now(timezone.utc).isoformat())

        await _recover(scheduler, online=(False, False, True))
        await _run_loop_once(scheduler)
        await _run_loop_once(scheduler)

        assert scheduler._claude_manager.send_message.call_count == 2
        summaries = [t for t in _dms(slack) if "couldn't reach" in t]
        assert len(summaries) == 1
        assert "2 missed task(s) now: Task 0, Task 1" in summaries[0]

    async def test_stays_offline_while_claude_still_fails(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path, {}, {})
        for task_id in ("t0", "t1"):
            await self._fail(scheduler, task_id)
        scheduler._claude_manager.send_message = AsyncMock(side_effect=[
            ClaudeUnreachableError("529"), _partial_unreachable(), _mock_result("ok"),
        ])
        waits = await _recover(scheduler, online=(True, True, True))
        assert waits == [60, 120, 240]
        assert len([t for t in _dms(slack) if "couldn't reach" in t]) == 1

    async def test_interrupted_turn_is_reported_but_not_rerun(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path)
        await self._fail(scheduler, exc=_partial_unreachable())
        assert scheduler._state["t0"].missed is False
        await _recover(scheduler)
        await _run_loop_once(scheduler)
        scheduler._claude_manager.send_message.assert_not_called()
        assert len(_dms(slack)) == 1
        assert "not rerun" in _dms(slack)[0] and "Task 0" in _dms(slack)[0]

    async def test_owners_only_hear_about_their_own_tasks(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path, {"output": "silent"}, {"output": "silent", "created_by": "U_OTHER"})
        for task_id in ("t0", "t1"):
            await self._fail(scheduler, task_id)
        await _recover(scheduler)
        sent = {c.kwargs["channel"]: c.kwargs["text"] for c in slack.chat_postMessage.call_args_list}
        assert set(sent) == {"U_SUPER", "U_OTHER"}
        assert "Task 1" not in sent["U_SUPER"] and "Task 0" not in sent["U_OTHER"]

    async def test_undelivered_result_is_resent_without_rerunning(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path)
        slack.chat_postMessage.side_effect = ConnectionError("no such name")
        with patch.object(scheduler, "_recover", AsyncMock()):
            await scheduler._execute_task(scheduler._tasks["t0"])
        slack.chat_postMessage.side_effect = None
        slack.chat_postMessage.reset_mock()

        await _recover(scheduler)
        assert _dms(slack) == ["*[Task 0]*\nall good"]
        scheduler._claude_manager.send_message.assert_called_once()

    async def test_slack_api_error_is_not_an_outage(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path)
        slack.chat_postMessage.side_effect = RuntimeError("channel_not_found")
        await scheduler._execute_task(scheduler._tasks["t0"])
        assert scheduler._offline_since is None
        assert scheduler._undelivered == []

    async def test_paused_task_is_not_rerun(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path)
        await self._fail(scheduler)
        scheduler.pause_task("t0")
        assert scheduler._state["t0"].missed is False
        await _recover(scheduler)
        scheduler._claude_manager.send_message.assert_not_called()

    async def test_stop_cancels_recovery(self, tmp_path, slack):
        scheduler = _outage_scheduler(tmp_path)
        scheduler._go_offline(time.time())
        recovery = scheduler._recovery_task
        await scheduler.stop()
        assert recovery.cancelled()

    @pytest.mark.parametrize(("statuses", "online"), [
        ((404, 200), True), ((502,), False), ((404, 503), False), ((None,), False),
    ])
    async def test_is_online(self, tmp_path, statuses, online):
        scheduler = _outage_scheduler(tmp_path)
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.get.side_effect = [
            httpx.ConnectError("no such name") if s is None else MagicMock(status_code=s) for s in statuses
        ]
        with (
            patch("src.scheduler.httpx.AsyncClient", return_value=client),
            patch.dict("os.environ", {"ANTHROPIC_BASE_URL": "http://auth-proxy:8080"}),
        ):
            assert await scheduler._is_online() is online
        assert client.get.call_args_list[0].args == ("http://auth-proxy:8080",)
