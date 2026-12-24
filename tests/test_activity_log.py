"""Tests for src.activity_log."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src import activity_log


def _line(days_ago: float, **fields) -> str:
    ts = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return json.dumps({"ts": ts.isoformat(), "kind": "task", **fields})


def _write(path: Path, *lines: str) -> None:
    path.write_text("".join(line + "\n" for line in lines))


def _ids(entries) -> list[str]:
    return [e["task_id"] for e in entries]


def test_default_path_is_in_data_dir():
    # Load a private copy: the autouse fixture patches the shared module.
    spec = importlib.util.spec_from_file_location("_activity_log_copy", activity_log.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert Path(module.ACTIVITY_LOG_PATH).parts[-2:] == ("data", "activity.jsonl")


class TestRecord:
    def test_appends_one_json_line_per_call(self, activity_log_path):
        activity_log.record("task", task_id="a", duration_s=1.5)
        activity_log.record("message", user_id="U1", text="line one\nline two \u2603")

        lines = activity_log_path.read_text().splitlines()
        assert len(lines) == 2
        first, second = (json.loads(line) for line in lines)
        assert {k: v for k, v in first.items() if k != "ts"} == {
            "kind": "task", "task_id": "a", "duration_s": 1.5,
        }
        assert second["kind"] == "message"
        assert second["text"] == "line one\nline two \u2603"

    def test_ts_is_current_utc_iso(self, activity_log_path):
        before = datetime.now(timezone.utc) - timedelta(seconds=1)
        activity_log.record("task", task_id="a")
        ts = datetime.fromisoformat(json.loads(activity_log_path.read_text())["ts"])
        assert ts.utcoffset() == timedelta(0)
        assert before <= ts <= datetime.now(timezone.utc) + timedelta(seconds=1)

    def test_creates_missing_parent_directory(self, tmp_path, monkeypatch):
        path = tmp_path / "data" / "activity.jsonl"
        monkeypatch.setattr(activity_log, "ACTIVITY_LOG_PATH", path)
        activity_log.record("task", task_id="a")
        assert json.loads(path.read_text())["task_id"] == "a"

    def test_io_failure_is_logged_not_raised(self, tmp_path, monkeypatch, caplog):
        blocker = tmp_path / "file"
        blocker.write_text("")
        monkeypatch.setattr(activity_log, "ACTIVITY_LOG_PATH", blocker / "activity.jsonl")
        with caplog.at_level(logging.WARNING):
            activity_log.record("task", task_id="a")
        assert any(r.name == "src.activity_log" for r in caplog.records)


class TestReadSince:
    def test_missing_file_gives_empty_list(self):
        assert activity_log.read_since(7) == []

    def test_reads_back_recorded_entries(self):
        activity_log.record("task", task_id="a", outcome="reported")
        [entry] = activity_log.read_since(1)
        assert entry["kind"] == "task"
        assert entry["task_id"] == "a"
        assert entry["outcome"] == "reported"
        assert "ts" in entry

    def test_only_returns_entries_within_window(self, activity_log_path):
        _write(
            activity_log_path,
            _line(8, task_id="old"), _line(6.9, task_id="recent"), _line(0, task_id="now"),
        )
        assert _ids(activity_log.read_since(7)) == ["recent", "now"]
        assert _ids(activity_log.read_since(1)) == ["now"]

    @pytest.mark.parametrize("bad", [
        "{not json", "", "42", '{"kind": "task"}', '{"ts": "garbage", "kind": "task"}',
        '{"ts": null, "kind": "task"}',
    ])
    def test_skips_corrupt_lines(self, activity_log_path, bad):
        _write(activity_log_path, _line(1, task_id="a"), bad, _line(0, task_id="b"))
        assert _ids(activity_log.read_since(7)) == ["a", "b"]


class TestPrune:
    def test_default_drops_entries_older_than_60_days(self, activity_log_path):
        _write(
            activity_log_path,
            _line(61, task_id="old"), _line(59, task_id="kept"), _line(0, task_id="now"),
        )
        activity_log.prune()
        entries = [json.loads(line) for line in activity_log_path.read_text().splitlines()]
        assert _ids(entries) == ["kept", "now"]

    def test_custom_days(self, activity_log_path):
        _write(activity_log_path, _line(5, task_id="old"), _line(1, task_id="kept"))
        activity_log.prune(days=3)
        assert _ids(activity_log.read_since(30)) == ["kept"]

    def test_missing_file_is_a_no_op(self, activity_log_path):
        activity_log.prune()
        assert not activity_log_path.exists()

    def test_corrupt_line_does_not_break_prune(self, activity_log_path):
        _write(activity_log_path, _line(61, task_id="old"), "{not json", _line(0, task_id="now"))
        activity_log.prune()
        assert _ids(activity_log.read_since(365)) == ["now"]

    def test_rewrite_is_atomic(self, activity_log_path, tmp_path):
        """The file is replaced, not truncated in place: a second hard link to
        the original keeps the original content. No temp file is left over."""
        _write(activity_log_path, _line(61, task_id="old"), _line(0, task_id="now"))
        original = activity_log_path.read_text()
        link = tmp_path / "original"
        os.link(activity_log_path, link)

        activity_log.prune()

        assert _ids(activity_log.read_since(365)) == ["now"]
        assert link.read_text() == original
        assert os.listdir(activity_log_path.parent) == [activity_log_path.name]

    def test_can_record_after_prune(self, activity_log_path):
        _write(activity_log_path, _line(61, task_id="old"), _line(1, task_id="kept"))
        activity_log.prune()
        activity_log.record("task", task_id="new")
        assert _ids(activity_log.read_since(7)) == ["kept", "new"]

    def test_failure_is_logged_not_raised(self, activity_log_path, monkeypatch, caplog):
        _write(activity_log_path, _line(61, task_id="old"))
        monkeypatch.setattr(activity_log.os, "replace", _raise_os_error)
        with caplog.at_level(logging.WARNING):
            activity_log.prune()
        assert any(r.name == "src.activity_log" for r in caplog.records)


def _raise_os_error(*args, **kwargs):
    raise OSError("disk full")


class TestDailyPrune:
    """record() prunes at most once a day, for bots that stay up for weeks."""

    @pytest.fixture
    def clock(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(time, "monotonic", lambda: now[0])
        return now

    def test_record_prunes_once_a_day(self, activity_log_path, clock):
        activity_log.prune()
        _write(activity_log_path, _line(61, task_id="old"))
        clock[0] += 86400 - 1
        activity_log.record("task", task_id="a")
        assert "old" in activity_log_path.read_text()
        clock[0] += 2
        activity_log.record("task", task_id="b")
        assert _ids(activity_log.read_since(365)) == ["a", "b"]

    def test_prune_failure_keeps_the_entry_and_is_not_retried_every_time(
        self, activity_log_path, clock, monkeypatch,
    ):
        calls = []

        def fail(*args):
            calls.append(args)
            raise OSError("disk full")

        _write(activity_log_path, _line(61, task_id="old"))
        monkeypatch.setattr(activity_log.os, "replace", fail)
        activity_log.record("task", task_id="a")
        activity_log.record("task", task_id="b")
        assert _ids(activity_log.read_since(7)) == ["a", "b"]
        assert len(calls) == 1
