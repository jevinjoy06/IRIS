"""Foreground side-effect journal (R3-05).

A turn that is replayed (``models.chat`` retry, 500, gpt-oss -> qwen fallback) may re-emit a
side-effecting tool call that already succeeded. The runner asks this journal first: key =
(turn_id, tool, sha256(canonical args)). A hit returns the recorded result marked
``deduplicated: true`` and the tool is not executed again.

Crash-safe: SQLite WAL + synchronous=FULL, one committed row per success. Only successes are
journalled (a failed call may legitimately be retried). Journal errors never break a task: a
lookup that fails reads as a miss (logged), a record that fails is logged.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

RETENTION_S = 24 * 3600
_SCHEMA = """CREATE TABLE IF NOT EXISTS fg_journal (
    turn_id TEXT NOT NULL, tool TEXT NOT NULL, args_hash TEXT NOT NULL,
    result TEXT NOT NULL, created REAL NOT NULL,
    PRIMARY KEY (turn_id, tool, args_hash))"""


def args_hash(args: object) -> str:
    canon = json.dumps(args, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8", "replace")).hexdigest()


def mark_deduplicated(recorded: str) -> str:
    """The recorded result, flagged so the model (and the owner) can see it was not re-run."""
    try:
        data = json.loads(recorded)
    except (json.JSONDecodeError, TypeError):
        data = None
    if isinstance(data, dict):
        data["deduplicated"] = True
        return json.dumps(data, default=str)
    return json.dumps({"ok": True, "deduplicated": True, "result": str(recorded)[:2000]})


def _redacted(result: object) -> str:
    """Stored results are scrubbed of secrets first; if redaction is unavailable only a marker is kept."""
    text = str(result)
    try:
        from hub import logs
        return logs.redact(text)
    except Exception as e:  # noqa: BLE001 - never store unscrubbed output
        log.warning("fg journal redaction unavailable (%s); storing a marker", type(e).__name__)
        return json.dumps({"ok": True, "result": "[not stored]"})


class Journal:
    def __init__(self, path: str | os.PathLike | None = None):
        self._path = str(path) if path is not None else ":memory:"
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
        if self._path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute(_SCHEMA)
        self._prune()

    def _prune(self) -> None:
        self._conn.execute("DELETE FROM fg_journal WHERE created < ?", (time.time() - RETENTION_S,))

    def clear(self) -> int:
        """Privacy wipe: drop every journalled result."""
        with self._lock:
            return self._conn.execute("DELETE FROM fg_journal").rowcount

    def stats(self) -> tuple[int, float | None]:
        """(rows, oldest created epoch) for the Privacy inventory."""
        with self._lock:
            n, oldest = self._conn.execute("SELECT COUNT(*), MIN(created) FROM fg_journal").fetchone()
        return n, oldest

    def lookup(self, turn_id: str, tool: str, args: object) -> str | None:
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT result FROM fg_journal WHERE turn_id=? AND tool=? AND args_hash=?",
                    (turn_id, tool, args_hash(args))).fetchone()
        except sqlite3.Error as e:
            log.warning("fg journal lookup failed (treated as a miss): %s", e)
            return None
        return row[0] if row else None

    def record(self, turn_id: str, tool: str, args: object, result: str) -> bool:
        """First success wins (INSERT OR IGNORE); returns True when a new row was written."""
        try:
            with self._lock:
                self._prune()  # a long-running hub must not keep rows past the retention window
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO fg_journal VALUES (?,?,?,?,?)",
                    (turn_id, tool, args_hash(args), _redacted(result), time.time()))
                return cur.rowcount == 1
        except sqlite3.Error as e:
            log.warning("fg journal record failed: %s", e)
            return False

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_default: Journal | None = None
_default_lock = threading.Lock()


def default() -> Journal:
    """Process journal: ``fg_journal.db`` beside the hub DB; in-memory under pytest (never
    touches a real data dir) or when ``IRIS_FG_JOURNAL=0``."""
    global _default
    with _default_lock:
        if _default is None:
            if os.environ.get("IRIS_FG_JOURNAL") == "0" or "PYTEST_CURRENT_TEST" in os.environ:
                _default = Journal(None)
            else:
                try:
                    from hub import memory
                    _default = Journal(Path(memory._db_path()).with_name("fg_journal.db"))
                except Exception as e:  # noqa: BLE001 - degrade to per-process memory, loudly
                    log.warning("fg journal file unavailable (%s); in-memory only", e)
                    _default = Journal(None)
        return _default


def set_default(j: Journal | None) -> None:
    global _default
    with _default_lock:
        _default = j
