# P9 Runtime Scheduling and Performance Report

## 1. Stage status

**PARTIAL** — the owner explicitly waived the P8-PASS prerequisite for
progression. P8 remains PARTIAL because runtime metrics/lifecycle integration
is incomplete, although the three till-core screen/element routes now return
live data in the current X11 session. P9 scheduling code builds and its tests
pass, but realistic full-load performance gates are not met or verified.

## 2. Environment and prerequisites

- Linux X11 environment previously audited and used for genuine capture checks.
- Rust/Cargo 1.93.1 available.
- `rustfmt` / `cargo fmt` unavailable; no system installation was attempted.
- No service was started, no screen frames were persisted, and the existing
  listener on port 8765 was not contacted or changed.
- The P8-PASS prerequisite waiver was explicitly granted by the owner for
  progression; it does not change P8's PARTIAL status.

## 3. Modified files

- Updated `crates/visioncore-runtime/Cargo.toml` with runtime component
  dependencies.
- Updated `crates/visioncore-runtime/src/lib.rs` with bounded scheduler queues,
  latest-frame replacement, worker entry points, adaptive-load signals,
  counters, and fixture metrics tests.
- Updated `crates/visioncore-ocr/src/lib.rs` with OCR cache clearing and a
  focused cache-clear test.
- P8 made additional API/accessibility changes; see [P8_REPORT.md](P8_REPORT.md).
- Added `docs/stages/P9_REPORT.md`.
- No files were deleted.

## 4. Commands

- `cargo build --workspace && cargo test --workspace -- --nocapture --test-threads=1`
- `cargo test -p visioncore-runtime -- --nocapture`
- `cargo check --workspace`
- `cargo fmt --check`
- `git status --short --branch`

## 5. Actual results

- Workspace build: exit 0.
- Workspace check: exit 0.
- Workspace tests: exit 0; 61 passed, 1 intentionally ignored, 0 failed.
- Runtime crate tests: exit 0; 7 passed, including bounded queues, latest-frame
  replacement, adaptive degradation/recovery, pause/cache-clear signaling, and
  synthetic metrics.
- Synthetic runtime metrics test: exit 0. A 64×64 synthetic fixture, 200
  samples, 677 ms total: P50 3214 µs, P95 4250 µs, P99 4307 µs, mean 3388 µs,
  max 4702 µs; sampled process CPU average 100.53%, peak 195.32%; RSS average
  5,200,697 bytes, peak 5,210,112 bytes, before 5,070,848 bytes, after
  5,210,112 bytes; CPU ticks 0→68; hardware acceleration false. These are
  fixture measurements only, not product performance results.
- `cargo fmt --check`: exit 101; Cargo reported `no such command: fmt`. This is
  BLOCKED-WAIVED; no formatter was installed.
- The full specification performance targets, real runtime/API throughput,
  event-loss rates under sustained load, queue/OCR backlog under realistic load,
  and 30-minute stability were not measured.

## 6. Acceptance matrix

| Requirement | Status | Evidence |
|---|---|---|
| P8 prerequisite | WAIVED | Owner explicitly waived P8-PASS prerequisite for progression; P8 remains PARTIAL |
| Real-time, asynchronous, and on-demand work use separate bounded queues | PARTIAL | Separate bounded queue interfaces and worker entry points; complete application lifecycle wiring is not present |
| Latest-frame policy replaces stale frames | PASS | Runtime unit test verifies replacement and newest sequence |
| OCR does not block capture/API work | PARTIAL | OCR worker uses `spawn_blocking`; end-to-end integrated scheduling/latency was not measured |
| High load adaptively degrades low-priority work | PARTIAL | Controller and worker tests verify signals under synthetic load; live load sampling/production wiring is incomplete |
| P50/P95/P99 and process resource metrics are recorded | PARTIAL | Synthetic fixture values above; not a real workload benchmark |
| Section 8 performance targets are met | NOT TESTED | No target-sized end-to-end workload or API throughput test |
| Frame drops, event losses, queue depth, and OCR backlog under sustained load | NOT TESTED | Queue backpressure is unit-tested; sustained rates/depths were not measured |
| Rust build and tests | PASS | Workspace build and test commands above |
| Formatting check | BLOCKED-WAIVED | `cargo fmt` unavailable; not installed |

## 7. Risks and open issues

- Runtime workers and adaptive controls are not integrated into the
  application lifecycle or API state; `/api/v1/metrics` does not expose P9
  measurements.
- The live compatibility-route test passes but is not a sustained-load or
  throughput benchmark.
- The fixture measurements do not establish specification performance.
- Continuous real-screen and full-load validation remains outstanding.
- `rustfmt` remains unavailable under the no-install constraint.

## 8. Git state

- `git status --short --branch`: `## No commits yet on master`; the project
  files are untracked in the project-local repository.
- No commit was created.

## 9. Next step

Proceed to P10 under the owner's explicit authorization despite P8/P9 PARTIAL
status. Preserve outstanding runtime-integration and performance items as
open work; do not promote them to PASS without evidence.
