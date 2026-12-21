# VisionCore Trajectory Store (P0 module B1)

SQLite record of every agent run: tasks, actions, and the snapshots that
bracket them. The point is audit/replay after the fact — `executed` is
never confused with `verified`, and an unchecked action stays
`verified=None` forever instead of silently reading as success.

Spec: `~/workspace/visioncore/p0-spec-20261221.md`. Pure standard library.
WAL journal (concurrent reader while the agent writes), parameterised SQL
only, thread-safe via an internal lock.

## Schema

```sql
tasks(id, goal, started_at, ended_at, status)          -- running|completed|failed|aborted
actions(id, task_id, seq, ts, kind, target_json, executed, verified,
        error, elapsed_ms, before_snapshot_id, after_snapshot_id)
snapshots(id, task_id, ts, source, element_count, elements_json, screenshot_path)
```

Timestamps are epoch seconds (float). `verified` is `1/0/NULL` in the DB
and `True/False/None` in Python. `seq` is assigned automatically per task
(1, 2, 3, ...). Element dicts inside `elements_json` follow the win-agent
element schema (id/name/control_type/bbox/enabled/patterns/focused/
offscreen/depth/parent_id/source/confidence[/value]).

## API

```python
from trajectory import TrajectoryStore

store = TrajectoryStore("trajectory.db")        # or ":memory:"
task_id = store.start_task("fill the form")
before = store.record_snapshot(task_id, "win-agent", elements=elements)
store.record_action(task_id, "click",
                    target={"element_id": "0/1", "name": "OK"},
                    executed=True, verified=True, elapsed_ms=120.0,
                    before_snapshot_id=before)
store.end_task(task_id, status="completed")     # completed|failed|aborted

timeline = store.timeline(task_id)
# {task, actions (seq order), snapshots (ts order),
#  events (both merged chronologically for replay)}
stats = store.stats()
# {tasks_total, tasks_by_status, actions_total, actions_executed,
#  actions_verified, actions_failed_verification, actions_unverified,
#  actions_with_error, execution_rate, verification_rate,
#  avg_elapsed_ms, snapshots_total, actions_by_kind}
```

Notes:

- `verification_rate = verified / (verified + failed)` over actions that
  were actually checked; unverified actions are counted separately and
  never as success. Rates are `None` when the denominator is zero.
- `record_snapshot(..., element_count=N)` without `elements` keeps only
  the count (elements_json NULL) when full elements are too bulky.
- Unknown task/snapshot ids, empty goal/kind, and non-bool `verified`
  raise `ValueError` — recording must fail loudly, not drop rows.
- `clock=` is injectable for deterministic tests.

## Tests

```bash
cd modules/trajectory && python3 -m unittest test_trajectory -v
```

Covers record + timeline replay ordering, tri-state verified round-trip,
failed verification/error rows, stats math (incl. empty-store `None`
rates), per-task seq, validation, and WAL + persistence on a real file.
