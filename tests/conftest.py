"""Shared fixtures."""

import pytest

from src import activity_log


@pytest.fixture(autouse=True)
def activity_log_path(tmp_path_factory, monkeypatch):
    """Point the activity log at a temp file so no test writes to data/."""
    path = tmp_path_factory.mktemp("activity") / "activity.jsonl"
    monkeypatch.setattr(activity_log, "ACTIVITY_LOG_PATH", path)
    # Set per test, so the daily prune doesn't depend on test order.
    monkeypatch.setattr(activity_log, "_last_prune", float("-inf"))
    return path
