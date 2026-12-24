"""Durable record of task runs and handled messages (JSONL).

Compile-only stub: behavior is specified by tests/test_activity_log.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

# Looked up at call time, so tests can patch it.
ACTIVITY_LOG_PATH = Path("data/activity.jsonl")


def record(kind: str, **fields: Any) -> None:
    raise NotImplementedError


def read_since(days: int) -> list[dict[str, Any]]:
    raise NotImplementedError


def prune(days: int = 60) -> None:
    raise NotImplementedError
