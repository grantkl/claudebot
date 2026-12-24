"""Tests for the self-review MCP server (src.mcp.self_review_server)."""

from __future__ import annotations

import importlib
import json
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest


def _make_sdk_mock() -> MagicMock:
    sdk = MagicMock()
    sdk.SdkMcpTool = MagicMock

    def _tool(name: str, description: str, schema: Any, **_: Any) -> Any:
        def decorator(fn: Any) -> Any:
            wrapper = MagicMock()
            wrapper.handler = fn
            wrapper.name = name
            wrapper.input_schema = schema
            return wrapper
        return decorator

    sdk.tool = _tool
    return sdk


sys.modules["claude_agent_sdk"] = _make_sdk_mock()
sys.modules.pop("src.mcp.self_review_server", None)

from src.mcp import scheduler_server, self_review_server  # noqa: E402

importlib.reload(self_review_server)

_report = self_review_server.self_review_report.handler

ME = "U_SUPER"
OTHER_SUPER = "U_SUPER2"


@contextmanager
def _as_user(user_id: str | None):
    """Run as *user_id*, as seen by claude_client.current_user_id()."""
    claude_client = importlib.import_module("src.claude_client")
    token = claude_client._current_user_id.set(user_id)
    try:
        yield
    finally:
        claude_client._current_user_id.reset(token)


def _definition(task_id: str, **overrides: Any) -> dict[str, Any]:
    """A task as returned by TaskScheduler.list_tasks()."""
    return {
        "id": task_id, "name": f"Name of {task_id}", "enabled": True, "paused": False,
        "rate_limit_paused": False, "schedule": "0 7 * * *", "next_run": None, "schedule_error": None,
        "last_run": None, "consecutive_failures": 0, "model": "sonnet",
        "mcp_servers": [], "output": "dm", "run_once": False, "created_by": ME,
        **overrides,
    }


@pytest.fixture(autouse=True)
def scheduler(monkeypatch):
    sched = MagicMock()
    sched.list_tasks.return_value = []
    monkeypatch.setattr(scheduler_server, "_scheduler", sched)
    return sched


@pytest.fixture(autouse=True)
def superuser_env(monkeypatch):
    # Spaces and empty items are tolerated, as in config.load_config().
    monkeypatch.setenv("SUPERUSER_IDS", f" {ME} , {OTHER_SUPER} ,,")


@pytest.fixture
def add(activity_log_path):
    """Append an entry to the activity log, *days_ago* days in the past."""
    def _add(kind: str, days_ago: float = 0, **fields: Any) -> None:
        ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        with open(activity_log_path, "a") as f:
            f.write(json.dumps({"ts": ts, "kind": kind, **fields}) + "\n")
    return _add


async def _run(user_id: str | None = ME, **args: Any) -> dict[str, Any]:
    with _as_user(user_id):
        result = await _report(args)
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


class TestToolSurface:
    def test_single_tool(self):
        assert [t.name for t in self_review_server.SELF_REVIEW_TOOLS] == ["self_review_report"]

    def test_days_schema(self):
        schema = self_review_server.self_review_report.input_schema
        assert set(schema["properties"]) == {"days"}
        days = schema["properties"]["days"]
        assert days["type"] == "integer"
        assert (days["minimum"], days["maximum"]) == (1, 30)
        assert "days" not in schema.get("required", [])


class TestReport:
    async def test_empty_log(self):
        report = await _run()
        assert report["tasks"] == {}
        assert report["stale_tasks"] == []
        assert report["messages"] == {
            "total": 0, "failed": 0, "rate_limited": 0, "failures_by_category": {}, "requests": [],
        }

    async def test_uninitialized_scheduler_is_an_error(self, monkeypatch):
        monkeypatch.setattr(scheduler_server, "_scheduler", None)
        with _as_user(ME):
            result = await _report({})
        assert result["is_error"] is True
        assert "Scheduler not initialized" in result["content"][0]["text"]

    async def test_days_defaults_to_seven(self, add):
        add("task", 8, task_id="t", outcome="reported", duration_s=1)
        add("task", 6, task_id="t", outcome="reported", duration_s=1)
        add("message", 8, user_id=ME, outcome="ok", duration_s=1, text="old")
        add("message", 6, user_id=ME, outcome="ok", duration_s=1, text="recent")
        report = await _run()
        assert report["tasks"]["t"]["runs"] == 1
        assert [r["text"] for r in report["messages"]["requests"]] == ["recent"]

    async def test_days_argument_sets_window(self, add):
        for days_ago in (20, 6, 1):
            add("task", days_ago, task_id="t", outcome="reported", duration_s=1)
        assert (await _run(days=2))["tasks"]["t"]["runs"] == 1
        assert (await _run(days=30))["tasks"]["t"]["runs"] == 3

    async def test_prunes_old_entries(self, add, activity_log_path):
        add("task", 90, task_id="ancient", outcome="reported", duration_s=1)
        add("task", 1, task_id="recent", outcome="reported", duration_s=1)
        await _run()
        content = activity_log_path.read_text()
        assert "ancient" not in content
        assert "recent" in content


class TestAccess:
    """Checked at run time: a hand-edited tasks.yaml skips owner-tier
    validation, and legacy ownerless tasks run with no user."""

    @pytest.fixture(autouse=True)
    def _data(self, add, scheduler):
        scheduler.list_tasks.return_value = [_definition("secret_task", enabled=False)]
        add("task", task_id="secret_task", outcome="failed", duration_s=1,
            error_category="internal", error="secret_error")
        add("message", user_id=ME, outcome="ok", duration_s=1, text="secret_text")
        add("message", user_id="U_AUTH", outcome="failed", duration_s=1, error_category="secret_category")

    async def _assert_denied(self, user_id):
        with _as_user(user_id):
            result = await _report({})
        assert result["is_error"] is True
        assert len(result["content"]) == 1
        text = result["content"][0]["text"]
        assert "superuser" in text.lower()
        assert "secret" not in text
        assert "stale_tasks" not in text

    @pytest.mark.parametrize("user_id", ["U_AUTH", None, "", "U_SUP", ME.lower()])
    async def test_non_superuser_is_denied(self, user_id):
        await self._assert_denied(user_id)

    @pytest.mark.parametrize("raw", [None, "", " , "])
    async def test_nobody_is_allowed_without_superusers(self, monkeypatch, raw):
        if raw is None:
            monkeypatch.delenv("SUPERUSER_IDS")
        else:
            monkeypatch.setenv("SUPERUSER_IDS", raw)
        for user_id in (ME, None, ""):
            await self._assert_denied(user_id)

    async def test_superuser_ids_are_read_at_call_time(self, monkeypatch):
        assert "secret_task" in (await _run(ME))["tasks"]
        monkeypatch.setenv("SUPERUSER_IDS", "U_NEW")
        await self._assert_denied(ME)
        assert "secret_task" in (await _run("U_NEW"))["tasks"]


class TestDaysValidation:
    """The handler enforces the range itself, not just the schema."""

    @pytest.mark.parametrize("days", [0, -1, 31, 365, 7.5, "7", "abc", True, [7]])
    async def test_invalid_days_is_an_error(self, add, days):
        add("task", task_id="some_task", outcome="reported", duration_s=1)
        with _as_user(ME):
            result = await _report({"days": days})
        assert result["is_error"] is True
        text = result["content"][0]["text"]
        assert "days" in text
        assert "1" in text and "30" in text
        assert "some_task" not in text

    @pytest.mark.parametrize("days", [1, 30])
    async def test_range_limits_are_accepted(self, add, days):
        add("task", task_id="t", outcome="reported", duration_s=1)
        assert (await _run(days=days))["tasks"]["t"]["runs"] == 1


class TestTasks:
    async def test_aggregates_per_task(self, add, scheduler):
        scheduler.list_tasks.return_value = [_definition("a"), _definition("b", enabled=False)]
        add("task", 3, task_id="a", outcome="reported", duration_s=2.0)
        add("task", 2, task_id="a", outcome="failed", duration_s=4.0,
            error_category="internal", error="first error")
        add("task", 1, task_id="a", outcome="failed", duration_s=6.0,
            error_category="network_error", error="latest error")
        add("task", 0, task_id="a", outcome="reported", duration_s=8.0)
        add("task", 1, task_id="b", outcome="nothing_to_report", duration_s=1.0)

        tasks = (await _run())["tasks"]

        assert set(tasks) == {"a", "b"}
        a = tasks["a"]
        assert a["runs"] == 4
        assert a["outcomes"] == {"reported": 2, "failed": 2}
        assert a["avg_duration_s"] == pytest.approx(5.0)
        assert a["last_error"] == "latest error"
        assert a["name"] == "Name of a"
        assert a["enabled"] is True
        assert tasks["b"]["outcomes"] == {"nothing_to_report": 1}
        assert tasks["b"]["last_error"] is None
        assert tasks["b"]["enabled"] is False

    async def test_removed_task_is_reported_without_definition(self, add):
        add("task", 1, task_id="gone", outcome="silent", duration_s=1.0)
        gone = (await _run())["tasks"]["gone"]
        assert gone["runs"] == 1
        assert gone.get("name") is None
        assert gone.get("enabled") is None


class TestStaleTasks:
    async def test_disabled_and_auto_paused_tasks(self, scheduler):
        scheduler.list_tasks.return_value = [
            _definition("healthy"),
            _definition("off", enabled=False),
            _definition("broken", paused=True, consecutive_failures=5),
        ]
        stale = {t["id"]: t for t in (await _run())["stale_tasks"]}
        assert set(stale) == {"off", "broken"}
        assert stale["off"]["name"] == "Name of off"
        assert "disabled" in stale["off"]["reason"].lower()
        assert stale["broken"]["name"] == "Name of broken"
        assert "paused" in stale["broken"]["reason"].lower()

    async def test_manual_and_rate_limit_pauses_are_not_stale(self, scheduler):
        """Only the circuit breaker (5 consecutive failures) is an auto-pause;
        a rate-limit pause lifts itself and a manual pause is deliberate."""
        scheduler.list_tasks.return_value = [
            _definition("manual", paused=True),
            _definition("limited", paused=True, rate_limit_paused=True, consecutive_failures=2),
            _definition("broken", paused=True, consecutive_failures=5),
        ]
        assert [t["id"] for t in (await _run())["stale_tasks"]] == ["broken"]

    async def test_finished_one_time_tasks_are_not_stale(self, scheduler):
        """A one-time task disables itself after its successful run."""
        scheduler.list_tasks.return_value = [
            _definition("done", run_once=True, enabled=False, last_run="2026-12-01T07:00:00+0000"),
            _definition("never_ran", run_once=True, enabled=False),
            _definition("broken", run_once=True, paused=True, consecutive_failures=5),
        ]
        stale = {t["id"]: t["reason"] for t in (await _run())["stale_tasks"]}
        assert set(stale) == {"never_ran", "broken"}
        assert "disabled" in stale["never_ran"]
        assert "paused" in stale["broken"]

    async def test_invalid_schedule_is_stale_and_report_still_works(self, add, monkeypatch, tmp_path):
        """Uses the real scheduler: list_tasks() must survive the bad cron."""
        from src.scheduler import TaskScheduler

        tasks_file = tmp_path / "tasks.yaml"
        tasks_file.write_text(json.dumps({"tasks": [
            {"id": "bad", "name": "Bad", "prompt": "p", "cron": "nope"},
            {"id": "good", "name": "Good", "prompt": "p", "cron": "0 7 * * *"},
        ]}))
        config = MagicMock(scheduler_timezone="UTC", scheduler_concurrency=1)
        monkeypatch.setattr(scheduler_server, "_scheduler", TaskScheduler(
            config, MagicMock(), "xoxb-test", str(tasks_file), str(tmp_path / "state.json"),
        ))
        add("task", task_id="good", outcome="reported", duration_s=1)
        report = await _run()
        assert report["tasks"]["good"]["runs"] == 1
        [stale] = report["stale_tasks"]
        assert (stale["id"], stale["name"]) == ("bad", "Bad")
        assert "invalid schedule" in stale["reason"]


class TestMessages:
    async def test_totals_and_failures_by_category(self, add):
        add("message", user_id=ME, outcome="ok", duration_s=1, text="hi")
        add("message", user_id="U_AUTH", outcome="ok", duration_s=1)
        add("message", user_id="U_AUTH", outcome="failed", duration_s=1, error_category="internal")
        add("message", user_id=ME, outcome="failed", duration_s=1, error_category="internal", text="x")
        add("message", user_id="U_X", outcome="failed", duration_s=1, error_category="network_error")
        add("task", task_id="t", outcome="failed", duration_s=1, error_category="internal", error="e")
        messages = (await _run())["messages"]
        assert messages["total"] == 5
        assert messages["failed"] == 3
        assert messages["failures_by_category"] == {"internal": 2, "network_error": 1}

    async def test_rate_limited_is_counted_separately(self, add):
        add("message", user_id=ME, outcome="ok", duration_s=1, text="hi")
        add("message", user_id=ME, outcome="rate_limited", duration_s=1, text="x")
        add("message", user_id="U_X", outcome="failed", duration_s=1, error_category="internal")
        messages = (await _run())["messages"]
        assert (messages["total"], messages["failed"], messages["rate_limited"]) == (3, 1, 1)
        assert messages["failures_by_category"] == {"internal": 1}

    async def test_only_requesting_superusers_text(self, add):
        add("message", 2, user_id=ME, outcome="ok", duration_s=1, text="mine")
        add("message", 1, user_id=OTHER_SUPER, outcome="ok", duration_s=1, text="theirs")

        mine = await _run(ME)
        assert [r["text"] for r in mine["messages"]["requests"]] == ["mine"]
        assert "ts" in mine["messages"]["requests"][0]
        assert "theirs" not in json.dumps(mine)

        theirs = await _run(OTHER_SUPER)
        assert [r["text"] for r in theirs["messages"]["requests"]] == ["theirs"]
        assert "mine" not in json.dumps(theirs)

    async def test_newest_first_capped_at_100(self, add):
        for i in range(105):
            add("message", 1 - i / 1000, user_id=ME, outcome="ok", duration_s=1, text=f"m{i}")
        messages = (await _run())["messages"]
        assert messages["total"] == 105
        assert [r["text"] for r in messages["requests"]] == [f"m{i}" for i in range(104, 4, -1)]
