"""VisionCore trajectory store: SQLite record of tasks, actions, snapshots.

Purpose: every agent run leaves a replayable, auditable trail so that
"executed" is never confused with "verified" after the fact.  Each action
row carries its own executed / verified tri-state (verified=None means
"not checked", never silently success), the error if any, elapsed time,
and the before/after snapshot ids that bracket it.

Spec: ~/workspace/visioncore/p0-spec-20261221.md (modules/trajectory/).
Pure standard library.  WAL journal, parameterised SQL only.

Tables
------
tasks(id, goal, started_at, ended_at, status)
actions(id, task_id, seq, ts, kind, target_json, executed, verified,
        error, elapsed_ms, before_snapshot_id, after_snapshot_id)
snapshots(id, task_id, ts, source, element_count, elements_json,
          screenshot_path)

Timestamps are epoch seconds (float).  ``verified`` is stored as
1 / 0 / NULL and surfaced as True / False / None.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional, Union

VERSION = "0.1.0"

TASK_STATUSES = {"running", "completed", "failed", "aborted"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    goal       TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at   REAL,
    status     TEXT NOT NULL DEFAULT 'running'
);
CREATE TABLE IF NOT EXISTS snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER NOT NULL REFERENCES tasks(id),
    ts              REAL NOT NULL,
    source          TEXT NOT NULL,
    element_count   INTEGER NOT NULL DEFAULT 0,
    elements_json   TEXT,
    screenshot_path TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id             INTEGER NOT NULL REFERENCES tasks(id),
    seq                 INTEGER NOT NULL,
    ts                  REAL NOT NULL,
    kind                TEXT NOT NULL,
    target_json         TEXT,
    executed            INTEGER NOT NULL DEFAULT 0,
    verified            INTEGER,
    error               TEXT,
    elapsed_ms          REAL,
    before_snapshot_id  INTEGER REFERENCES snapshots(id),
    after_snapshot_id   INTEGER REFERENCES snapshots(id),
    UNIQUE (task_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_actions_task_seq ON actions(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_snapshots_task_ts ON snapshots(task_id, ts);
"""


def _bool_to_int(value: Optional[bool]) -> Optional[int]:
    if value is None:
        return None
    return 1 if value else 0


def _int_to_bool(value: Optional[int]) -> Optional[bool]:
    if value is None:
        return None
    return bool(value)


class TrajectoryStore:
    """SQLite-backed trajectory recorder.

    ``path`` may be a filesystem path or ``":memory:"`` (tests).
    ``clock`` is injectable for deterministic tests; it must return
    epoch seconds as a float.
    """

    def __init__(
        self,
        path: Union[str, Path] = ":memory:",
        clock: Callable[[], float] = time.time,
        busy_timeout_ms: int = 5000,
    ) -> None:
        if isinstance(busy_timeout_ms, bool) or not isinstance(
            busy_timeout_ms, int
        ) or busy_timeout_ms < 0:
            raise ValueError("busy_timeout_ms must be a non-negative integer")
        self.path = str(path)
        self._clock = clock
        self.busy_timeout_ms = busy_timeout_ms
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            self.path,
            check_same_thread=False,
            timeout=busy_timeout_ms / 1000.0,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            # WAL lets a reader (dashboard / replay) run while the agent
            # writes.  It is a no-op for :memory: databases.
            # busy_timeout: another process sharing this DB (dashboard /
            # second agent) must wait for the write lock instead of
            # failing immediately with "database is locked" and losing
            # the audit row.
            self._conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    # -- lifecycle -----------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "TrajectoryStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def journal_mode(self) -> str:
        """Actual journal mode reported by SQLite (e.g. 'wal')."""
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower()

    # -- tasks ----------------------------------------------------------

    def start_task(self, goal: str, started_at: Optional[float] = None) -> int:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be a non-empty string")
        ts = self._clock() if started_at is None else float(started_at)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO tasks (goal, started_at, status) VALUES (?, ?, 'running')",
                (goal, ts),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def end_task(
        self,
        task_id: int,
        status: str = "completed",
        ended_at: Optional[float] = None,
    ) -> dict:
        if status not in TASK_STATUSES or status == "running":
            raise ValueError(
                "end status must be one of completed/failed/aborted, got %r" % status
            )
        ts = self._clock() if ended_at is None else float(ended_at)
        with self._lock:
            current = self._require_task(task_id)
            if current != "running":
                # A terminal status is part of the audit trail; it
                # must never be overwritten after the fact.
                raise ValueError(
                    "task %r already ended with status %r; "
                    "terminal status cannot be overwritten"
                    % (task_id, current)
                )
            self._conn.execute(
                "UPDATE tasks SET ended_at = ?, status = ? WHERE id = ?",
                (ts, status, task_id),
            )
            self._conn.commit()
        return self.get_task(task_id)

    def get_task(self, task_id: int) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, goal, started_at, ended_at, status FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            raise ValueError("unknown task_id: %r" % (task_id,))
        return dict(row)

    # -- snapshots ------------------------------------------------------

    def record_snapshot(
        self,
        task_id: int,
        source: str,
        elements: Optional[list] = None,
        element_count: Optional[int] = None,
        screenshot_path: Optional[str] = None,
        ts: Optional[float] = None,
    ) -> int:
        """Record one observation snapshot; returns its id.

        ``element_count`` defaults to len(elements) when elements are
        given, else 0.  Pass it explicitly when only a count is kept
        (elements_json left NULL to save space).
        """
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a non-empty string")
        if elements is not None and not isinstance(elements, list):
            raise ValueError("elements must be a list or None")
        if element_count is None:
            element_count = len(elements) if elements is not None else 0
        if element_count < 0:
            raise ValueError("element_count must be >= 0")
        elements_json = (
            json.dumps(elements, ensure_ascii=False) if elements is not None else None
        )
        when = self._clock() if ts is None else float(ts)
        with self._lock:
            self._require_task(task_id)
            cur = self._conn.execute(
                "INSERT INTO snapshots"
                " (task_id, ts, source, element_count, elements_json, screenshot_path)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, when, source, int(element_count), elements_json, screenshot_path),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    # -- actions --------------------------------------------------------

    def record_action(
        self,
        task_id: int,
        kind: str,
        target: Any = None,
        executed: bool = False,
        verified: Optional[bool] = None,
        error: Optional[str] = None,
        elapsed_ms: Optional[float] = None,
        before_snapshot_id: Optional[int] = None,
        after_snapshot_id: Optional[int] = None,
        ts: Optional[float] = None,
    ) -> int:
        """Record one action; returns its id.  ``seq`` is assigned
        automatically as the next per-task sequence number.

        ``verified=None`` means the effect was not checked.  It is
        stored as NULL and must never be read back as success.
        """
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("kind must be a non-empty string")
        if not isinstance(executed, bool):
            # bool("false") is True: a truthy string/int must never be
            # recorded as an executed action.
            raise ValueError("executed must be a boolean")
        if verified is not None and not isinstance(verified, bool):
            raise ValueError("verified must be True, False or None")
        if verified is True and not executed:
            # An action that never ran cannot have a verified effect;
            # accepting it would put a fake success into stats.
            raise ValueError(
                "verified=True requires executed=True; "
                "an unexecuted action cannot be verified"
            )
        if elapsed_ms is not None and elapsed_ms < 0:
            raise ValueError("elapsed_ms must be >= 0")
        target_json = (
            json.dumps(target, ensure_ascii=False) if target is not None else None
        )
        when = self._clock() if ts is None else float(ts)
        with self._lock:
            self._require_task(task_id)
            for snap_id in (before_snapshot_id, after_snapshot_id):
                if snap_id is not None:
                    row = self._conn.execute(
                        "SELECT 1 FROM snapshots WHERE id = ?", (snap_id,)
                    ).fetchone()
                    if row is None:
                        raise ValueError("unknown snapshot_id: %r" % (snap_id,))
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM actions WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            seq = int(row[0])
            cur = self._conn.execute(
                "INSERT INTO actions"
                " (task_id, seq, ts, kind, target_json, executed, verified,"
                "  error, elapsed_ms, before_snapshot_id, after_snapshot_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    seq,
                    when,
                    kind,
                    target_json,
                    _bool_to_int(executed),
                    _bool_to_int(verified),
                    error,
                    None if elapsed_ms is None else float(elapsed_ms),
                    before_snapshot_id,
                    after_snapshot_id,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    # -- replay / reporting ---------------------------------------------

    def timeline(self, task_id: int) -> dict:
        """Full replay view of one task.

        Returns {task, actions, snapshots, events} where actions are in
        seq order, snapshots in ts order, and events is both merged
        chronologically (each event tagged type='action'|'snapshot')
        for step-by-step replay.
        """
        task = self.get_task(task_id)
        with self._lock:
            action_rows = self._conn.execute(
                "SELECT id, task_id, seq, ts, kind, target_json, executed,"
                " verified, error, elapsed_ms, before_snapshot_id,"
                " after_snapshot_id FROM actions WHERE task_id = ?"
                " ORDER BY seq ASC",
                (task_id,),
            ).fetchall()
            snapshot_rows = self._conn.execute(
                "SELECT id, task_id, ts, source, element_count,"
                " elements_json, screenshot_path FROM snapshots"
                " WHERE task_id = ? ORDER BY ts ASC, id ASC",
                (task_id,),
            ).fetchall()
        actions = [self._action_dict(r) for r in action_rows]
        snapshots = [self._snapshot_dict(r) for r in snapshot_rows]
        events = (
            [dict(type="action", **a) for a in actions]
            + [dict(type="snapshot", **s) for s in snapshots]
        )
        events.sort(key=lambda e: (e["ts"], 0 if e["type"] == "snapshot" else 1, e["id"]))
        return {
            "task": task,
            "actions": actions,
            "snapshots": snapshots,
            "events": events,
        }

    def stats(self) -> dict:
        """Aggregate counts across all tasks.

        verification_rate is verified / (verified + failed) over actions
        that were actually checked; unverified actions are reported
        separately and never counted as success.  Rates are None when
        their denominator is zero.
        """
        with self._lock:
            tasks_total = self._scalar("SELECT COUNT(*) FROM tasks")
            by_status = {
                r[0]: r[1]
                for r in self._conn.execute(
                    "SELECT status, COUNT(*) FROM tasks GROUP BY status"
                ).fetchall()
            }
            actions_total = self._scalar("SELECT COUNT(*) FROM actions")
            executed = self._scalar(
                "SELECT COUNT(*) FROM actions WHERE executed = 1"
            )
            verified = self._scalar(
                "SELECT COUNT(*) FROM actions WHERE verified = 1"
            )
            failed = self._scalar(
                "SELECT COUNT(*) FROM actions WHERE verified = 0"
            )
            unverified = self._scalar(
                "SELECT COUNT(*) FROM actions WHERE verified IS NULL"
            )
            with_error = self._scalar(
                "SELECT COUNT(*) FROM actions WHERE error IS NOT NULL"
            )
            snapshots_total = self._scalar("SELECT COUNT(*) FROM snapshots")
            avg_elapsed = self._conn.execute(
                "SELECT AVG(elapsed_ms) FROM actions WHERE elapsed_ms IS NOT NULL"
            ).fetchone()[0]
            by_kind = {
                r[0]: r[1]
                for r in self._conn.execute(
                    "SELECT kind, COUNT(*) FROM actions GROUP BY kind"
                ).fetchall()
            }
        checked = verified + failed
        return {
            "tasks_total": tasks_total,
            "tasks_by_status": by_status,
            "actions_total": actions_total,
            "actions_executed": executed,
            "actions_verified": verified,
            "actions_failed_verification": failed,
            "actions_unverified": unverified,
            "actions_with_error": with_error,
            "execution_rate": (executed / actions_total) if actions_total else None,
            "verification_rate": (verified / checked) if checked else None,
            "avg_elapsed_ms": avg_elapsed,
            "snapshots_total": snapshots_total,
            "actions_by_kind": by_kind,
        }

    # -- internals ------------------------------------------------------

    def _require_task(self, task_id: int) -> str:
        """Return the task's status, raising for an unknown task."""
        row = self._conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise ValueError("unknown task_id: %r" % (task_id,))
        return str(row[0])

    def _scalar(self, sql: str) -> int:
        return int(self._conn.execute(sql).fetchone()[0])

    @staticmethod
    def _action_dict(row: sqlite3.Row) -> dict:
        d = dict(row)
        d["target"] = json.loads(d.pop("target_json")) if d["target_json"] else None
        d["executed"] = bool(d["executed"])
        d["verified"] = _int_to_bool(d["verified"])
        return d

    @staticmethod
    def _snapshot_dict(row: sqlite3.Row) -> dict:
        d = dict(row)
        raw = d.pop("elements_json")
        d["elements"] = json.loads(raw) if raw else None
        return d
