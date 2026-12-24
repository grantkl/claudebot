"""Durable record of task runs and handled messages (JSONL)."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Looked up at call time, so tests can patch it.
ACTIVITY_LOG_PATH = Path("data/activity.jsonl")


def record(kind: str, **fields: Any) -> None:
    """Append one entry. Never raises: a logging failure must not break the turn."""
    try:
        entry = {"ts": datetime.now(timezone.utc).isoformat(), "kind": kind, **fields}
        line = json.dumps(entry) + "\n"
        ACTIVITY_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(ACTIVITY_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        logger.warning("Failed to record %s activity", kind, exc_info=True)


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
    """Drop entries older than *days* days (and corrupt lines), atomically."""
    if not ACTIVITY_LOG_PATH.exists():
        return
    entries = read_since(days)
    tmp = ACTIVITY_LOG_PATH.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    os.replace(tmp, ACTIVITY_LOG_PATH)
