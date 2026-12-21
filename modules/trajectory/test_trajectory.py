"""Tests for trajectory.py (SQLite TrajectoryStore)."""

import os
import tempfile
import unittest

from trajectory import TrajectoryStore


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


ELEMENTS = [
    {"id": "0/1", "name": "OK", "control_type": "button",
     "bbox": [10, 10, 60, 40], "enabled": True, "patterns": ["invoke"],
     "focused": False, "offscreen": False, "depth": 2, "parent_id": "0",
     "source": "uia", "confidence": 1.0},
    {"id": "0/2", "name": "Name", "control_type": "edit",
     "bbox": [10, 50, 200, 80], "enabled": True, "patterns": ["value"],
     "focused": True, "offscreen": False, "depth": 2, "parent_id": "0",
     "source": "uia", "confidence": 1.0, "value": "hello"},
]


class TrajectoryTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.store = TrajectoryStore(":memory:", clock=self.clock)

    def tearDown(self):
        self.store.close()

    def test_record_and_timeline_replay(self):
        task_id = self.store.start_task("fill the form")
        before = self.store.record_snapshot(task_id, "win-agent", elements=ELEMENTS)
        self.clock.advance(0.5)
        action_id = self.store.record_action(
            task_id, "click",
            target={"element_id": "0/1", "name": "OK"},
            executed=True, verified=True, elapsed_ms=120.0,
            before_snapshot_id=before,
        )
        self.clock.advance(0.5)
        after = self.store.record_snapshot(
            task_id, "win-agent", elements=ELEMENTS[:1],
            screenshot_path="/tmp/after.png",
        )
        self.store.record_action(
            task_id, "type", target={"text": "hi"},
            executed=True, verified=None, after_snapshot_id=after,
        )
        self.clock.advance(1.0)
        task = self.store.end_task(task_id, status="completed")

        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["started_at"], 1000.0)
        self.assertEqual(task["ended_at"], 1002.0)

        timeline = self.store.timeline(task_id)
        self.assertEqual(timeline["task"]["goal"], "fill the form")
        self.assertEqual([a["seq"] for a in timeline["actions"]], [1, 2])
        first, second = timeline["actions"]
        self.assertEqual(first["id"], action_id)
        self.assertEqual(first["kind"], "click")
        self.assertEqual(first["target"], {"element_id": "0/1", "name": "OK"})
        self.assertIs(first["executed"], True)
        self.assertIs(first["verified"], True)
        self.assertEqual(first["before_snapshot_id"], before)
        self.assertIsNone(first["after_snapshot_id"])
        # Unverified stays None -- never read back as success.
        self.assertIsNone(second["verified"])
        self.assertEqual(second["after_snapshot_id"], after)

        self.assertEqual(len(timeline["snapshots"]), 2)
        snap = timeline["snapshots"][0]
        self.assertEqual(snap["element_count"], 2)
        self.assertEqual(snap["elements"][1]["value"], "hello")
        self.assertEqual(timeline["snapshots"][1]["screenshot_path"], "/tmp/after.png")

        # Merged replay events are chronological.
        kinds = [(e["type"], e["id"]) for e in timeline["events"]]
        self.assertEqual(
            kinds,
            [("snapshot", before), ("action", first["id"]),
             ("snapshot", after), ("action", second["id"])],
        )

    def test_failed_verification_and_error_recorded(self):
        task_id = self.store.start_task("click stale button")
        self.store.record_action(
            task_id, "click", executed=True, verified=False,
            error="element gone after act", elapsed_ms=300.0,
        )
        self.store.record_action(
            task_id, "click", executed=False, verified=False,
            error="ambiguous ref, not executed",
        )
        self.store.end_task(task_id, status="failed")
        actions = self.store.timeline(task_id)["actions"]
        self.assertIs(actions[0]["verified"], False)
        self.assertIs(actions[1]["executed"], False)
        self.assertEqual(actions[1]["error"], "ambiguous ref, not executed")

    def test_stats(self):
        t1 = self.store.start_task("one")
        self.store.record_snapshot(t1, "uia", element_count=10)
        self.store.record_action(t1, "click", executed=True, verified=True,
                                 elapsed_ms=100.0)
        self.store.record_action(t1, "click", executed=True, verified=False,
                                 error="no effect", elapsed_ms=200.0)
        self.store.record_action(t1, "key", executed=True, verified=None)
        self.store.record_action(t1, "key", executed=False, verified=False,
                                 error="refused")
        self.store.end_task(t1, status="failed")
        t2 = self.store.start_task("two")

        stats = self.store.stats()
        self.assertEqual(stats["tasks_total"], 2)
        self.assertEqual(stats["tasks_by_status"], {"failed": 1, "running": 1})
        self.assertEqual(stats["actions_total"], 4)
        self.assertEqual(stats["actions_executed"], 3)
        self.assertEqual(stats["actions_verified"], 1)
        self.assertEqual(stats["actions_failed_verification"], 2)
        self.assertEqual(stats["actions_unverified"], 1)
        self.assertEqual(stats["actions_with_error"], 2)
        self.assertEqual(stats["snapshots_total"], 1)
        self.assertEqual(stats["actions_by_kind"], {"click": 2, "key": 2})
        self.assertAlmostEqual(stats["execution_rate"], 0.75)
        # 1 verified / 3 checked; the unverified one is not a success.
        self.assertAlmostEqual(stats["verification_rate"], 1 / 3)
        self.assertAlmostEqual(stats["avg_elapsed_ms"], 150.0)
        self.assertEqual(self.store.get_task(t2)["status"], "running")

    def test_stats_empty_rates_are_none(self):
        stats = self.store.stats()
        self.assertEqual(stats["tasks_total"], 0)
        self.assertIsNone(stats["execution_rate"])
        self.assertIsNone(stats["verification_rate"])
        self.assertIsNone(stats["avg_elapsed_ms"])

    def test_seq_is_per_task(self):
        t1 = self.store.start_task("a")
        t2 = self.store.start_task("b")
        self.store.record_action(t1, "click", executed=True)
        self.store.record_action(t2, "click", executed=True)
        self.store.record_action(t1, "click", executed=True)
        self.assertEqual(
            [a["seq"] for a in self.store.timeline(t1)["actions"]], [1, 2])
        self.assertEqual(
            [a["seq"] for a in self.store.timeline(t2)["actions"]], [1])

    def test_validation(self):
        with self.assertRaises(ValueError):
            self.store.start_task("  ")
        task_id = self.store.start_task("ok")
        with self.assertRaises(ValueError):
            self.store.record_action(task_id, "")
        with self.assertRaises(ValueError):
            self.store.record_action(9999, "click")
        with self.assertRaises(ValueError):
            self.store.record_action(task_id, "click", verified="yes")
        with self.assertRaises(ValueError):
            self.store.record_action(task_id, "click", before_snapshot_id=9999)
        with self.assertRaises(ValueError):
            self.store.record_snapshot(9999, "uia")
        with self.assertRaises(ValueError):
            self.store.end_task(task_id, status="running")
        with self.assertRaises(ValueError):
            self.store.timeline(9999)

    def test_unexecuted_verified_true_rejected(self):
        # Regression P1-11: executed=False + verified=True is a fake
        # success and must never reach the store or its stats.
        task_id = self.store.start_task("fake success")
        with self.assertRaises(ValueError):
            self.store.record_action(
                task_id, "click", executed=False, verified=True)
        self.assertEqual(self.store.stats()["actions_total"], 0)
        self.assertEqual(self.store.stats()["actions_verified"], 0)
        # The honest combinations still record fine.
        self.store.record_action(task_id, "click", executed=False,
                                 verified=False)
        self.store.record_action(task_id, "click", executed=False,
                                 verified=None)
        self.store.record_action(task_id, "click", executed=True,
                                 verified=True)
        self.assertEqual(self.store.stats()["actions_verified"], 1)

    def test_executed_must_be_bool(self):
        # Regression P1-11: bool("false") is True; truthy non-bools
        # must be rejected, not coerced into "executed".
        task_id = self.store.start_task("types")
        for bad in ("false", "true", 1, 0, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.store.record_action(task_id, "click", executed=bad)
        self.assertEqual(self.store.stats()["actions_total"], 0)

    def test_end_task_terminal_status_cannot_be_overwritten(self):
        # Regression P1-12: completed -> failed rewrite of the audit
        # trail is refused and the original ending stands.
        task_id = self.store.start_task("finish once")
        self.store.end_task(task_id, status="completed")
        ended_at = self.store.get_task(task_id)["ended_at"]
        self.clock.advance(10.0)
        with self.assertRaises(ValueError):
            self.store.end_task(task_id, status="failed")
        with self.assertRaises(ValueError):
            self.store.end_task(task_id, status="completed")
        task = self.store.get_task(task_id)
        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["ended_at"], ended_at)

    def test_busy_timeout_is_set(self):
        # Regression P1-13: shared-DB writers wait instead of losing
        # rows to an immediate "database is locked".
        row = self.store._conn.execute("PRAGMA busy_timeout").fetchone()
        self.assertEqual(row[0], 5000)
        with TrajectoryStore(":memory:", busy_timeout_ms=1234) as other:
            row = other._conn.execute("PRAGMA busy_timeout").fetchone()
            self.assertEqual(row[0], 1234)
        with self.assertRaises(ValueError):
            TrajectoryStore(":memory:", busy_timeout_ms=-1)

    def test_wal_and_persistence_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "traj.db")
            with TrajectoryStore(path, clock=self.clock) as store:
                self.assertEqual(store.journal_mode(), "wal")
                task_id = store.start_task("persist me")
                store.record_action(task_id, "click", executed=True, verified=True)
            with TrajectoryStore(path) as reopened:
                timeline = reopened.timeline(task_id)
                self.assertEqual(timeline["task"]["goal"], "persist me")
                self.assertEqual(len(timeline["actions"]), 1)


if __name__ == "__main__":
    unittest.main()
