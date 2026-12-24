"""Durable record of task runs and handled messages (JSONL)."""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Looked up at call time, so tests can patch it.
ACTIVITY_LOG_PATH = Path("data/activity.jsonl")

_PRUNE_INTERVAL_SECONDS = 24 * 60 * 60
_last_prune = float("-inf")  # time.monotonic()


def record(kind: str, **fields: Any) -> None:
    """Append one entry, and prune once a day.

    Never raises: a logging failure must not break the turn.
    """
    try:
        entry = {"ts": datetime.now(timezone.utc).isoformat(), "kind": kind, **fields}
        line = json.dumps(entry) + "\n"
        ACTIVITY_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(ACTIVITY_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        logger.warning("Failed to record %s activity", kind, exc_info=True)
    if time.monotonic() - _last_prune >= _PRUNE_INTERVAL_SECONDS:
        prune()


def read_since(days: int) -> list[dict[str, Any]]:
    """Entries from the last *days* days, oldest first. Corrupt lines are skipped."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    entries: list[dict[str, Any]] = []
    try:
        with open(ACTIVITY_LOG_PATH, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    if datetime.fromisoformat(entry["ts"]) >= cutoff:
                        entries.append(entry)
                except (ValueError, KeyError, TypeError):
                    continue
    except FileNotFoundError:
        pass
    return entries


def prune(days: int = 60) -> None:
    """Drop entries older than *days* days (and corrupt lines), atomically. Never raises."""
    global _last_prune
    _last_prune = time.monotonic()  # set first, so a failure isn't retried on every record()
    try:
        if not ACTIVITY_LOG_PATH.exists():
            return
        entries = read_since(days)
        tmp = ACTIVITY_LOG_PATH.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        os.replace(tmp, ACTIVITY_LOG_PATH)
    except Exception:
        logger.warning("Failed to prune the activity log", exc_info=True)
