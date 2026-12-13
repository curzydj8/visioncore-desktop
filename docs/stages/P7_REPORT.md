# P7 Object Memory and Tracking Report

## 1. Stage status

**PASS** — SQLite metadata persistence, stable IDs, event sequence continuity,
restart restoration, matching, state changes, suppression, and retention passed
workspace build and tests.

## 2. Environment and prerequisites

- P6 was PASS.
- Added `rusqlite` 0.44.0 with bundled SQLite, avoiding a system SQLite
  development-package dependency. Crate metadata reports MIT licensing and
  Rust 1.89 minimum; the configured Rust 1.93.1 toolchain satisfies it.
- The bundled SQLite build completed on this Ubuntu environment.
- No services were started, and no screen frames were saved.

## 3. Modified files

- Updated workspace `Cargo.toml` and `Cargo.lock`.
- Updated `crates/visioncore-memory/Cargo.toml` and
  `crates/visioncore-tracking/Cargo.toml`.
- Implemented SQLite metadata/event persistence in
  `crates/visioncore-memory/src/lib.rs`.
- Implemented stable object state and event tracking in
  `crates/visioncore-tracking/src/lib.rs`.
- Added `docs/stages/P7_REPORT.md`.
- No files were deleted.

## 4. Commands

- `cargo info rusqlite`
- `cargo build --workspace`
- `cargo test --workspace -- --nocapture`

## 5. Actual results

- Workspace build: exit 0.
- Workspace tests: exit 0; 40 passed, 1 intentionally ignored, 0 failed.
- Memory tests: stable ID allocation/sequence, SQLite reopen persistence, and
  bounded event queries/retention passed.
- Tracking tests: stable ID through source-key changes, debounced movement,
  delayed hidden/removal, merged change notifications, coordinate-only
  non-matching, restart restoration, and ambiguous identity reporting passed.
- Restart fixtures use metadata-only SQLite files under the ignored
  `target/p7-state-tests/` directory; they contain no captured frames.
- `cargo fmt --check`: BLOCKED-WAIVED; `rustfmt` is unavailable and was not
  installed.

## 6. Acceptance matrix

| Requirement | Status | Evidence |
|---|---|---|
| Stable runtime IDs and state versions | PASS | Allocator and tracker tests |
| Preserve first/last-seen and last-changed metadata | PASS | Persisted tracker state |
| Required event types and monotonically increasing sequence | PASS | Event enum, SQLite AUTOINCREMENT, sequence tests |
| Distinguish temporary absence from removal | PASS | Two-miss hidden threshold, 30-second removal grace |
| Debounce movement/visibility and merge field changes | PASS | Tracker tests |
| Avoid coordinate-only identity | PASS | Different semantic object fixture |
| Report ambiguous reconstruction | PASS | UNKNOWN and NEW event test |
| Restore objects and IDs after restart | PASS | Reopened SQLite integration test |
| Retain/prune history | PASS | Bounded event query and age-pruning test |
| Persist metadata only, never frames | PASS | SQLite schema has object/event metadata; tests use synthetic metadata |
| Build and tests | PASS | Workspace commands above |

## 7. Risks and open issues

- Semantic matching is deliberately conservative and rule-based; ambiguous
  candidates generate `UNKNOWN` and a new stable ID rather than guessing.
- Event retention is exposed as an explicit age-pruning operation; no automatic
  scheduler invokes it yet.
- `rusqlite` maintenance activity was not independently audited. System-SQLite
  linkage is an alternative but would require development packages not present
  in the original P0 inventory.
- Upstream must continue marking sensitive observations so P6 redaction occurs
  before persistent metadata reaches this crate.

## 8. Git state

- Branch: `master`; no commits.
- Project files remain untracked in the project-local repository, as at P1.
- P7 changes are limited to the workspace manifests/lockfile, memory and
  tracking crates, and this report.

## 9. Next stage

P8 implements the authenticated REST and WebSocket API; the runtime scheduler
and lifecycle orchestration are handled in P9.
