"""Autonomous task scheduler for running background tasks on cron/interval schedules."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import httpx
import yaml
from croniter import croniter

from . import activity_log
from .authorized_users import AUTHORIZED_MCP_SERVERS, EVERYONE_MCP_SERVERS, FILESYSTEM_TOOLS
from .error_utils import PartialTurnError, classify_error, is_claude_unreachable, plan_limit_notice

if TYPE_CHECKING:
    from slack_sdk.web.async_client import AsyncWebClient

    from .claude_client import ClaudeManager
    from .config import Config

logger = logging.getLogger(__name__)

NOTHING_TO_REPORT = "NOTHING_TO_REPORT"

# What computing a next run raises for a bad schedule: croniter errors are
# ValueErrors, and values of the wrong type raise the other two.
_SCHEDULE_ERRORS = (ValueError, AttributeError, TypeError)

# While offline: how often to check the connection, and the longest wait between
# trial runs when the connection looks fine but Claude still fails.
_OFFLINE_CHECK_SECONDS = 60
_OFFLINE_MAX_WAIT_SECONDS = 900

# Fields a scheduler_update_task call may change. id and created_by are fixed.
_UPDATABLE_FIELDS = {
    "name", "prompt", "cron", "interval_seconds", "mcp_servers",
    "output", "model", "enabled", "run_once",
}


@dataclass
class TaskDefinition:
    id: str
    name: str
    prompt: str
    cron: str | None = None
    interval_seconds: int | None = None
    mcp_servers: list[str] = field(default_factory=list)
    output: str = "dm"  # "dm" or "silent"
    model: str = "sonnet"
    enabled: bool = True
    run_once: bool = False
    created_by: str | None = None


@dataclass
class TaskState:
    last_run_time: str | None = None  # ISO 8601
    consecutive_failures: int = 0
    paused: bool = False
    rate_limit_paused: bool = False  # True if paused by rate limiter
    missed: bool = False  # True if due while offline; run once when back


class TaskScheduler:
    def __init__(
        self,
        config: Config,
        claude_manager: ClaudeManager,
        slack_token: str,
        tasks_file: str,
        state_file: str,
    ) -> None:
        self._config = config
        self._claude_manager = claude_manager
        self._slack_token = slack_token
        self._tasks_file = tasks_file
        self._state_file = state_file
        self._tasks: dict[str, TaskDefinition] = {}
        self._state: dict[str, TaskState] = {}
        self._loop_task: asyncio.Task[None] | None = None
        self._semaphore = asyncio.Semaphore(config.scheduler_concurrency)
        self._in_flight: set[asyncio.Task[None]] = set()
        self._executing_ids: set[str] = set()
        self._tz = ZoneInfo(config.scheduler_timezone)
        self._rate_limit_resume_task: asyncio.Task[None] | None = None
        # Set while Claude or Slack is unreachable; no tasks start meanwhile
        self._offline_since: float | None = None
        self._recovery_task: asyncio.Task[None] | None = None
        self._interrupted: list[TaskDefinition] = []  # cut off mid-turn; not rerun
        self._undelivered: list[tuple[str, str]] = []  # (recipient, message)
        # Bad schedules already logged, by task id
        self._logged_bad_schedules: dict[str, tuple[Any, Any]] = {}

        self._load_tasks()
        self._load_state()

    def validate_task_mcp_servers(self, task_data: dict[str, Any]) -> None:
        """Validate that the task creator is allowed to use the requested MCP servers.

        Uses the same per-tier server sets as Slack.
        """
        created_by = task_data.get("created_by")
        if created_by is None:
            return
        if created_by in self._config.superuser_ids:
            allowed = self._claude_manager.registered_mcp_server_names
        elif created_by in self._config.authorized_user_ids:
            allowed = AUTHORIZED_MCP_SERVERS
        else:
            allowed = EVERYONE_MCP_SERVERS
        disallowed = [s for s in task_data.get("mcp_servers", []) if s not in allowed]
        if disallowed:
            raise ValueError(
                f"User {created_by} is not allowed to use MCP servers: {', '.join(disallowed)}"
            )

    def _validate_cron(self, cron: Any, interval_seconds: Any) -> None:
        """Raise ValueError if *cron* can't be scheduled.

        None means no cron, and so does "" when there is an interval instead.
        """
        if cron is None or (cron == "" and interval_seconds):
            return
        try:
            croniter(cron, datetime.now(tz=self._tz)).get_next(datetime)
        except _SCHEDULE_ERRORS as e:
            raise ValueError(f"Invalid cron expression {cron!r}: {e}") from e

    def check_can_manage(self, task_id: str, requester: str | None) -> None:
        """Raise PermissionError unless *requester* may manage *task_id*.

        Superusers may manage any task. Everyone else may only manage tasks
        they own; legacy tasks without an owner are superuser-only. Missing
        tasks pass so the caller reports "not found".
        """
        task = self._tasks.get(task_id)
        if task is None:
            return
        if requester is not None and requester in self._config.superuser_ids:
            return
        if requester is None or task.created_by != requester:
            raise PermissionError(f"You can only manage tasks you created; '{task_id}' is not yours.")

    def _load_tasks(self) -> None:
        """Load task definitions from YAML file."""
        path = Path(self._tasks_file)
        if not path.exists():
            logger.warning("Tasks file not found: %s", self._tasks_file)
            return
        with open(path) as f:
            data = yaml.safe_load(f)
        if not data or "tasks" not in data:
            logger.warning("No tasks found in %s", self._tasks_file)
            return
        self._tasks = {}
        for task_data in data["tasks"]:
            task = TaskDefinition(
                id=task_data["id"],
                name=task_data["name"],
                prompt=task_data["prompt"],
                cron=task_data.get("cron"),
                interval_seconds=task_data.get("interval_seconds"),
                mcp_servers=task_data.get("mcp_servers", []),
                output=task_data.get("output", "dm"),
                model=task_data.get("model", "sonnet"),
                enabled=task_data.get("enabled", True),
                run_once=task_data.get("run_once", False),
                created_by=task_data.get("created_by"),
            )
            self._tasks[task.id] = task
        logger.info("Loaded %d tasks from %s", len(self._tasks), self._tasks_file)

    def _load_state(self) -> None:
        """Load task state from JSON file."""
        path = Path(self._state_file)
        if not path.exists():
            return
        try:
            with open(path) as f:
                data = json.load(f)
            for task_id, state_data in data.items():
                self._state[task_id] = TaskState(
                    last_run_time=state_data.get("last_run_time"),
                    consecutive_failures=state_data.get("consecutive_failures", 0),
                    paused=state_data.get("paused", False),
                    rate_limit_paused=state_data.get("rate_limit_paused", False),
                    missed=state_data.get("missed", False),
                )
        except (json.JSONDecodeError, OSError):
            logger.exception("Failed to load scheduler state from %s", self._state_file)

    def _save_state(self) -> None:
        """Save task state to JSON file."""
        path = Path(self._state_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        for task_id, state in self._state.items():
            data[task_id] = {
                "last_run_time": state.last_run_time,
                "consecutive_failures": state.consecutive_failures,
                "paused": state.paused,
                "rate_limit_paused": state.rate_limit_paused,
                "missed": state.missed,
            }
        with open(path, "w") as f:
            json.dump(data, f, indent=2)

    async def start(self) -> None:
        """Start the scheduler background loop."""
        self._loop_task = asyncio.create_task(self._scheduler_loop())
        logger.info("Task scheduler started with %d tasks", len(self._tasks))

    async def stop(self) -> None:
        """Stop the scheduler and wait for in-flight tasks."""
        if self._rate_limit_resume_task is not None:
            self._rate_limit_resume_task.cancel()
            try:
                await self._rate_limit_resume_task
            except asyncio.CancelledError:
                pass
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            try:
                await self._recovery_task
            except asyncio.CancelledError:
                pass
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
        if self._in_flight:
            await asyncio.gather(*self._in_flight, return_exceptions=True)
        self._save_state()

    async def _scheduler_loop(self) -> None:
        """Main loop that checks for tasks to execute every 15 seconds."""
        while True:
            try:
                await asyncio.sleep(15)
                now = time.time()
                for task_id, task in self._tasks.items():
                    if not task.enabled:
                        continue
                    state = self._state.get(task_id, TaskState())
                    if state.paused:
                        continue
                    if task_id in self._executing_ids:
                        continue
                    try:
                        next_run = self._compute_next_run(task, state)
                    except _SCHEDULE_ERRORS as e:
                        # Skip only this task, and log each bad schedule once
                        schedule = (task.cron, task.interval_seconds)
                        if self._logged_bad_schedules.get(task_id) != schedule:
                            self._logged_bad_schedules[task_id] = schedule
                            logger.error("Skipping task %s: invalid schedule: %s", task_id, e)
                        continue
                    self._logged_bad_schedules.pop(task_id, None)
                    if state.missed or (next_run is not None and next_run <= now):
                        if self._offline_since is not None:
                            if not state.missed:
                                state.missed = True
                                self._state[task_id] = state
                                self._save_state()
                            continue
                        self._executing_ids.add(task_id)
                        t = asyncio.create_task(self._execute_with_semaphore(task))
                        self._in_flight.add(t)
                        t.add_done_callback(self._in_flight.discard)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error in scheduler loop")

    async def _execute_with_semaphore(self, task: TaskDefinition) -> None:
        """Execute a task with concurrency limiting."""
        async with self._semaphore:
            await self._execute_task(task)

    async def _execute_task(self, task: TaskDefinition) -> None:
        """Execute a single scheduled task."""
        task_id = task.id
        state = self._state.setdefault(task_id, TaskState())
        thread_ts = f"scheduler-{task_id}-{int(time.time())}"

        prompt = (
            f"{task.prompt}\n\n"
            f"If there is nothing meaningful to report, respond with exactly: {NOTHING_TO_REPORT}\n"
            f"IMPORTANT: If any tool call fails or returns an error, that IS something meaningful"
            f" to report. Report the error so it can be investigated. Only use {NOTHING_TO_REPORT}"
            f" when tools succeed but return no noteworthy data."
        )

        # Strip "scheduler" from MCP server names to prevent recursion
        mcp_server_names = {s for s in task.mcp_servers if s != "scheduler"}

        # Determine privileges based on task creator
        if task.created_by in self._config.superuser_ids:
            authorized, superuser = True, True
        elif task.created_by in self._config.authorized_user_ids:
            authorized, superuser = True, False
        elif task.created_by is None:
            # Legacy tasks (no creator) get full privileges for backward compat
            authorized, superuser = True, True
        else:
            authorized, superuser = False, False

        logger.info("Executing scheduled task: %s (%s)", task.name, task_id)

        started = time.monotonic()
        started_at = time.time()
        activity: dict[str, Any] | None = None  # stays None if the run is cancelled
        try:
            # The task runs as its owner: user_id scopes per-user tools (e.g.
            # memory) to the owner; legacy ownerless tasks run with no user.
            result = await self._claude_manager.send_message(
                thread_ts,
                prompt,
                model=task.model,
                mcp_server_names=mcp_server_names,
                disallowed_tools=None if superuser else list(FILESYSTEM_TOOLS),
                authorized=authorized,
                superuser=superuser,
                user_id=task.created_by,
                auto_recall=bool(task.created_by) and "memory" in task.mcp_servers,
            )
            response = result.text

            # Claude plan-limit messages come back as a successful response body,
            # not an exception. Detect and route to the pause flow so we don't
            # spam DMs and keep burning the limit.
            if notice := plan_limit_notice(response):
                activity = {"outcome": "rate_limited"}
                await self._pause_all_for_rate_limit(self._rate_limit_reset(notice))
                return

            state.last_run_time = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            state.consecutive_failures = 0
            state.missed = False

            # Send DM if response is actionable
            outcome = "silent"
            if task.output == "dm" and NOTHING_TO_REPORT not in response:
                delivered = await self._send_dm(response, task.name, user_id=task.created_by)
                outcome = "reported" if delivered else "delivery_failed"
            elif task.output == "dm":
                outcome = "nothing_to_report"
                logger.info("Task %s DM suppressed (NOTHING_TO_REPORT). Response: %s", task_id, response[:200])

            # Auto-disable one-time tasks after successful execution
            if task.run_once:
                task.enabled = False
                self._save_tasks()
                logger.info("One-time task %s auto-disabled after execution", task_id)

            activity = {"outcome": outcome}
            logger.info("Task %s completed successfully", task_id)
        except Exception as exc:
            classified = classify_error(exc)
            logger.exception(
                "Task %s (%s) failed [%s]: %s",
                task.name, task_id, classified.category, classified.log_message,
            )

            # Check for API rate limit error
            if notice := plan_limit_notice(exc):
                activity = {"outcome": "rate_limited"}
                await self._pause_all_for_rate_limit(self._rate_limit_reset(notice))
                # Don't count this as a task-specific failure
                return

            # PartialTurnError's message includes tool inputs; keep only the names.
            if isinstance(exc, PartialTurnError):
                error_msg = ", ".join(call.split("(", 1)[0] for call in exc.tool_calls)
            else:
                error_msg = str(exc)
            activity = {
                "outcome": "failed",
                "error_category": classified.category,
                "error": error_msg[:300],
            }

            if is_claude_unreachable(exc):
                # Not the task's fault, so it doesn't count toward auto-pausing
                if isinstance(exc, PartialTurnError):
                    # Rerunning could repeat side effects; wait for the next schedule
                    state.last_run_time = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                    state.missed = False
                    self._interrupted.append(task)
                else:
                    state.missed = True
                self._go_offline(started_at)
                return

            state.missed = False
            state.consecutive_failures += 1
            if state.consecutive_failures >= 5:
                state.paused = True
                logger.warning(
                    "Task %s (%s) paused after %d consecutive failures",
                    task.name, task_id, state.consecutive_failures,
                )
                await self._send_dm(
                    f"Scheduled task *{task.name}* has been automatically paused "
                    f"after {state.consecutive_failures} consecutive failures.\n"
                    f"Last error ({classified.category}): {classified.log_message}",
                    "Scheduler Alert",
                    user_id=task.created_by,
                )
        finally:
            if activity is not None:
                activity_log.record(
                    "task", task_id=task_id,
                    duration_s=round(time.monotonic() - started, 2), **activity,
                )
            self._executing_ids.discard(task_id)
            await self._claude_manager.remove_session(thread_ts)
            self._save_state()

    async def _send_dm(self, text: str, task_name: str, user_id: str | None = None) -> bool:
        """Send a DM to a specific user, or broadcast to all superusers if user_id is None.

        Returns whether at least one recipient got it.
        """
        from slack_sdk.web.async_client import AsyncWebClient

        client = AsyncWebClient(token=self._slack_token)
        message = f"*[{task_name}]*\n{text}"
        recipients = [user_id] if user_id else list(self._config.superuser_ids)
        delivered = False
        for recipient in recipients:
            delivered = await self._post_dm(client, recipient, message) or delivered
        return delivered

    async def _post_dm(self, client: AsyncWebClient, recipient: str, message: str) -> bool:
        """Post one DM. If Slack can't be reached, keep it to send once back online."""
        try:
            await client.chat_postMessage(channel=recipient, text=message, unfurl_links=False, unfurl_media=False)
            return True
        except OSError:  # includes aiohttp's connection errors and timeouts
            logger.exception("Couldn't reach Slack to DM %s; will resend once back online", recipient)
            self._undelivered.append((recipient, message))
            self._go_offline(time.time())
        except Exception:
            logger.exception("Failed to send DM to %s", recipient)
        return False

    # --- Outage handling ---

    def _go_offline(self, since: float) -> None:
        """Stop starting tasks until Claude and Slack are reachable again."""
        if self._offline_since is not None:
            return
        self._offline_since = since
        logger.warning("Claude or Slack is unreachable; holding scheduled tasks until it's back")
        self._recovery_task = asyncio.create_task(self._recover())

    async def _is_online(self) -> bool:
        """Whether both the Claude API and Slack can be reached."""
        claude_url = os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                for url in (claude_url, "https://slack.com/api/api.test"):
                    # Any answer below 500 will do; auth-proxy sends 502 when cut off
                    if (await client.get(url)).status_code >= 500:
                        return False
        except httpx.HTTPError:
            return False
        return True

    def _missed_tasks(self) -> list[TaskDefinition]:
        return [
            task for task_id, task in self._tasks.items()
            if task.enabled
            and task_id not in self._executing_ids
            and (state := self._state.get(task_id)) is not None
            and state.missed and not state.paused
        ]

    async def _recover(self) -> None:
        """Wait for the connection, then release missed tasks and unsent DMs."""
        wait = _OFFLINE_CHECK_SECONDS
        while True:
            await asyncio.sleep(wait)
            try:
                if not await self._is_online():
                    wait = _OFFLINE_CHECK_SECONDS
                    continue
                # Try one task first: Claude can still fail with the connection up
                trial = self._missed_tasks()[:1]
                if trial:
                    cut_off = len(self._interrupted)
                    self._executing_ids.add(trial[0].id)
                    await self._execute_with_semaphore(trial[0])
                    if self._state[trial[0].id].missed or len(self._interrupted) > cut_off:
                        wait = min(wait * 2, _OFFLINE_MAX_WAIT_SECONDS)
                        continue
                break
            except Exception:
                logger.exception("Error while waiting to come back online")

        since, self._offline_since = self._offline_since, None
        rerun = trial + self._missed_tasks()  # the main loop picks up the rest
        interrupted, self._interrupted = self._interrupted, []
        undelivered, self._undelivered = self._undelivered, []
        logger.info(
            "Back online. Missed tasks to run: %d, interrupted: %d, unsent DMs: %d",
            len(rerun), len(interrupted), len(undelivered),
        )
        await self._send_outage_summary(since or time.time(), rerun, interrupted)

        from slack_sdk.web.async_client import AsyncWebClient

        client = AsyncWebClient(token=self._slack_token)
        for recipient, message in undelivered:
            await self._post_dm(client, recipient, message)

    async def _send_outage_summary(
        self, since: float, rerun: list[TaskDefinition], interrupted: list[TaskDefinition],
    ) -> None:
        """Tell each owner which of their tasks an outage affected."""
        start, end = (
            datetime.fromtimestamp(t, tz=self._tz).strftime("%a %-I:%M %p") for t in (since, time.time())
        )
        for owner in dict.fromkeys(task.created_by for task in rerun + interrupted):
            lines = [f"I couldn't reach Claude or Slack from {start} to {end}."]
            if names := [t.name for t in rerun if t.created_by == owner]:
                lines.append(f"Running {len(names)} missed task(s) now: {', '.join(names)}")
            if names := list(dict.fromkeys(t.name for t in interrupted if t.created_by == owner)):
                lines.append(
                    f"Cut off partway and not rerun, in case some steps already happened: {', '.join(names)}"
                )
            await self._send_dm("\n".join(lines), "Back online", user_id=owner)

    # --- Rate limit handling ---

    @staticmethod
    def _parse_rate_limit_reset(error_message: str) -> datetime | None:
        """Parse reset time from a rate limit error message.

        Matches "resets 5am (UTC)", "resets 5:30pm (UTC)" and, when the reset is
        over 24 hours away, "resets Dec 26, 5am (UTC)" (plus a year if it isn't
        the current one). Returns a timezone-aware UTC datetime.
        """
        match = re.search(
            r"resets\s+(?:([a-z]{3} \d{1,2})(?:, (\d{4}))?, )?(\d{1,2})(?::(\d{2}))?(am|pm)\s*\(UTC\)",
            error_message, re.IGNORECASE,
        )
        if not match:
            return None

        date, year, hour, minute, ampm = match.groups()
        now_utc = datetime.now(timezone.utc)
        day = f"{date} {year or now_utc.year}" if date else f"{now_utc:%b %d %Y}"
        try:
            reset = datetime.strptime(
                f"{day} {hour}:{minute or '00'}{ampm}", "%b %d %Y %I:%M%p"
            ).replace(tzinfo=timezone.utc)
        except ValueError:
            return None

        # A bare time that is already past means tomorrow
        if not date and reset <= now_utc:
            reset += timedelta(days=1)

        return reset

    @classmethod
    def _rate_limit_reset(cls, notice: str) -> datetime:
        """Reset time from a plan-limit notice, or one hour from now if unparseable."""
        return cls._parse_rate_limit_reset(notice) or datetime.now(timezone.utc) + timedelta(hours=1)

    async def _pause_all_for_rate_limit(self, reset_utc: datetime) -> None:
        """Pause all active tasks due to rate limiting and schedule auto-resume."""
        # Don't create duplicate resume tasks
        if (
            self._rate_limit_resume_task is not None
            and not self._rate_limit_resume_task.done()
        ):
            logger.info("Rate limit resume already scheduled, skipping duplicate")
            return

        # Pause all enabled, non-paused tasks and mark them as rate_limit_paused
        paused_names = []
        for task_id, task in self._tasks.items():
            if not task.enabled:
                continue
            state = self._state.setdefault(task_id, TaskState())
            if state.paused:
                continue  # already paused (manually) — don't touch
            state.paused = True
            state.rate_limit_paused = True
            paused_names.append(task.name)

        self._save_state()

        # Format reset time for display in configured timezone
        reset_local = reset_utc.astimezone(self._tz)
        reset_display = reset_local.strftime("%-I:%M %p %Z")

        # Send DM to all superusers
        if paused_names:
            msg = (
                f":warning: *Rate limit hit* — all {len(paused_names)} active scheduled "
                f"tasks have been paused.\n"
                f"Auto-resume scheduled for *{reset_display}* (+ 60s buffer).\n"
                f"Paused tasks: {', '.join(paused_names)}"
            )
            await self._send_dm(msg, "Rate Limit Alert")

        # Schedule the resume
        buffer_seconds = 60
        now_utc = datetime.now(timezone.utc)
        sleep_seconds = (reset_utc - now_utc).total_seconds() + buffer_seconds
        sleep_seconds = max(sleep_seconds, 60)  # minimum 60s sleep

        logger.warning(
            "Rate limit detected. Paused %d tasks. Resuming in %.0f seconds at %s",
            len(paused_names),
            sleep_seconds,
            reset_display,
        )

        self._rate_limit_resume_task = asyncio.create_task(
            self._rate_limit_resume_after(sleep_seconds)
        )

    async def _rate_limit_resume_after(self, sleep_seconds: float) -> None:
        """Sleep until reset time, then resume all rate-limit-paused tasks."""
        try:
            await asyncio.sleep(sleep_seconds)

            resumed_names = []
            already_resumed = 0
            for task_id, task in self._tasks.items():
                state = self._state.get(task_id)
                if state is None:
                    continue
                if not state.rate_limit_paused:
                    continue
                # If the user manually resumed the task in the meantime,
                # clear the stale flag but don't announce it as resumed.
                if not state.paused:
                    state.rate_limit_paused = False
                    already_resumed += 1
                    continue
                state.paused = False
                state.rate_limit_paused = False
                state.consecutive_failures = 0
                resumed_names.append(task.name)

            self._save_state()

            if already_resumed:
                logger.info(
                    "Rate limit resume: %d task(s) were already manually resumed; "
                    "cleared stale rate_limit_paused flag without re-announcing.",
                    already_resumed,
                )

            if resumed_names:
                msg = (
                    f":white_check_mark: *Rate limit lifted* — {len(resumed_names)} "
                    f"tasks have been resumed.\n"
                    f"Resumed tasks: {', '.join(resumed_names)}"
                )
                await self._send_dm(msg, "Rate Limit Alert")

            logger.info(
                "Rate limit resume complete. Resumed %d tasks.", len(resumed_names)
            )
        except asyncio.CancelledError:
            logger.info("Rate limit resume task was cancelled")
            raise
        except Exception:
            logger.exception("Error during rate limit resume")
        finally:
            self._rate_limit_resume_task = None

    def _compute_next_run(
        self, task: TaskDefinition, state: TaskState
    ) -> float | None:
        """Compute the next run time for a task."""
        if task.cron:
            if state.last_run_time:
                base = datetime.fromisoformat(state.last_run_time)
                cron = croniter(task.cron, base.astimezone(self._tz))
                next_dt = cron.get_next(datetime)
                return next_dt.timestamp()
            else:
                # Task has never run — schedule for the next future match.
                # Seed croniter 60 seconds in the past so that if `now` falls
                # within the current cron-minute window, it is still returned
                # as the next occurrence instead of being skipped.
                now = datetime.now(tz=self._tz)
                cron = croniter(task.cron, now - timedelta(seconds=60))
                next_dt = cron.get_next(datetime)
                return next_dt.timestamp()
        elif task.interval_seconds:
            if state.last_run_time:
                last = datetime.fromisoformat(state.last_run_time)
                return last.timestamp() + task.interval_seconds
            else:
                # First run: run immediately
                return 0.0
        return None

    # --- Task management methods (called by MCP tools) ---

    def list_tasks(self) -> list[dict[str, Any]]:
        """List all tasks with their status and next run time."""
        result = []
        for task_id, task in self._tasks.items():
            state = self._state.get(task_id, TaskState())
            schedule_error = None
            try:
                next_run = self._compute_next_run(task, state)
            except _SCHEDULE_ERRORS as e:
                next_run, schedule_error = None, str(e)
            next_run_str = (
                datetime.fromtimestamp(next_run, tz=self._tz).isoformat()
                if next_run is not None
                else None
            )
            result.append({
                "id": task.id,
                "name": task.name,
                "enabled": task.enabled,
                "paused": state.paused,
                "rate_limit_paused": state.rate_limit_paused,
                "schedule": task.cron or f"every {task.interval_seconds}s",
                "next_run": next_run_str,
                "schedule_error": schedule_error,
                "last_run": state.last_run_time,
                "consecutive_failures": state.consecutive_failures,
                "model": task.model,
                "mcp_servers": task.mcp_servers,
                "output": task.output,
                "run_once": task.run_once,
                "created_by": task.created_by,
            })
        return result

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        """Get full task details including prompt."""
        task = self._tasks.get(task_id)
        if task is None:
            return None
        state = self._state.get(task_id, TaskState())
        return {
            "id": task.id,
            "name": task.name,
            "prompt": task.prompt,
            "cron": task.cron,
            "interval_seconds": task.interval_seconds,
            "mcp_servers": task.mcp_servers,
            "output": task.output,
            "model": task.model,
            "enabled": task.enabled,
            "run_once": task.run_once,
            "created_by": task.created_by,
            "paused": state.paused,
            "rate_limit_paused": state.rate_limit_paused,
            "last_run": state.last_run_time,
            "consecutive_failures": state.consecutive_failures,
        }

    def add_task(self, task_data: dict[str, Any]) -> TaskDefinition:
        """Add a new task and save to YAML.

        ``task_data["created_by"]`` is trusted here; the MCP tool sets it from
        the real requester.
        """
        if task_data["id"] in self._tasks:
            raise ValueError(f"Task '{task_data['id']}' already exists")
        self.validate_task_mcp_servers(task_data)
        self._validate_cron(task_data.get("cron"), task_data.get("interval_seconds"))
        task = TaskDefinition(
            id=task_data["id"],
            name=task_data["name"],
            prompt=task_data["prompt"],
            cron=task_data.get("cron"),
            interval_seconds=task_data.get("interval_seconds"),
            mcp_servers=task_data.get("mcp_servers", []),
            output=task_data.get("output", "dm"),
            model=task_data.get("model", "sonnet"),
            enabled=task_data.get("enabled", True),
            run_once=task_data.get("run_once", False),
            created_by=task_data.get("created_by"),
        )
        self._tasks[task.id] = task
        self._save_tasks()
        return task

    def remove_task(self, task_id: str) -> bool:
        """Remove a task."""
        if task_id not in self._tasks:
            return False
        del self._tasks[task_id]
        self._state.pop(task_id, None)
        self._save_tasks()
        self._save_state()
        return True

    def update_task(self, task_id: str, updates: dict[str, Any]) -> bool:
        """Update an existing task's fields.

        ``id`` and ``created_by`` can't be changed, and a new ``mcp_servers``
        list is validated against the owner's tier (the task runs as its owner).
        """
        task = self._tasks.get(task_id)
        if task is None:
            return False
        forbidden = set(updates) - _UPDATABLE_FIELDS
        if forbidden:
            raise ValueError(f"Cannot update field(s): {', '.join(sorted(forbidden))}")
        if "mcp_servers" in updates:
            self.validate_task_mcp_servers({
                "created_by": task.created_by, "mcp_servers": updates["mcp_servers"],
            })
        if "cron" in updates:
            self._validate_cron(
                updates["cron"], updates.get("interval_seconds", task.interval_seconds),
            )
        for key, value in updates.items():
            setattr(task, key, value)
        self._save_tasks()
        return True

    def pause_task(self, task_id: str) -> bool:
        """Pause a task."""
        if task_id not in self._tasks:
            return False
        state = self._state.setdefault(task_id, TaskState())
        state.paused = True
        state.missed = False  # resuming later shouldn't trigger a stale run
        self._save_state()
        return True

    def resume_task(self, task_id: str) -> bool:
        """Resume a paused task."""
        if task_id not in self._tasks:
            return False
        state = self._state.setdefault(task_id, TaskState())
        state.paused = False
        # Clear rate_limit_paused too, so the pending auto-resume timer
        # doesn't later announce this task as "resumed" spuriously.
        state.rate_limit_paused = False
        state.consecutive_failures = 0
        self._save_state()
        return True

    async def trigger_task(self, task_id: str) -> bool:
        """Immediately trigger a task execution."""
        task = self._tasks.get(task_id)
        if task is None:
            return False
        t = asyncio.create_task(self._execute_with_semaphore(task))
        self._in_flight.add(t)
        t.add_done_callback(self._in_flight.discard)
        return True

    def reload_tasks(self) -> int:
        """Reload tasks from YAML file. Returns count of loaded tasks."""
        self._load_tasks()
        return len(self._tasks)

    def _save_tasks(self) -> None:
        """Save current tasks back to YAML file."""
        path = Path(self._tasks_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        tasks_data = []
        for task in self._tasks.values():
            task_dict: dict[str, Any] = {
                "id": task.id,
                "name": task.name,
                "prompt": task.prompt,
            }
            if task.cron:
                task_dict["cron"] = task.cron
            if task.interval_seconds:
                task_dict["interval_seconds"] = task.interval_seconds
            task_dict["mcp_servers"] = task.mcp_servers
            task_dict["output"] = task.output
            task_dict["model"] = task.model
            task_dict["enabled"] = task.enabled
            if task.run_once:
                task_dict["run_once"] = True
            if task.created_by:
                task_dict["created_by"] = task.created_by
            tasks_data.append(task_dict)
        with open(path, "w") as f:
            yaml.dump({"tasks": tasks_data}, f, default_flow_style=False, sort_keys=False)
