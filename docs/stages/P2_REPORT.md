# P2 Real X11 Capture Report

## 1. Stage status

**PARTIAL** — real X11 capture, frame validation, pause/resume, one-slot buffering,
build, and stability validation passed. The crate's maintenance cadence could
not be independently verified because external metadata access was denied.

## 2. Environment and prerequisites

- Rust/Cargo 1.93.1.
- `DISPLAY=:0`; X.Org 21.1.22 is reachable.
- XRandR reports one connected VGA display at 1024x768.
- `XDG_SESSION_TYPE` was `tty` in the command environment, but direct X11
  protocol queries and a real frame capture succeeded against `:0`.
- No service was started and no screen data was persisted.

## 3. Changed files

- Updated `crates/visioncore-capture/Cargo.toml` and
  `crates/visioncore-capture/src/lib.rs`.
- Cargo updated `Cargo.lock`.
- Added `docs/stages/P2_REPORT.md`.
- No files were deleted.

## 4. Commands

- `cargo info x11rb`
- `cargo build --workspace`
- `cargo test --workspace -- --nocapture`
- `cargo test -p visioncore-capture -- --ignored --nocapture`
- Read-only `xdpyinfo`, `xrandr`, and process inspection.
- A read-only crate metadata HTTP request returned HTTP 403; no retry was made.

## 5. Results

- `x11rb` 0.14.0: license `MIT OR Apache-2.0`; declared minimum Rust 1.68;
  source/API was inspected locally.
- Workspace build: PASS.
- Workspace tests: PASS; 3 capture tests passed, one 10-minute test was ignored
  in the normal run; application tests 4/4 and common tests 5/5 passed.
- Real capture test observed 1024x768 RGBA8, stride 4096, one monitor.
- Ten-minute real capture test: PASS; elapsed 600.235 seconds; 1,640 frames;
  measured 2.732 FPS; 1,639 replaced frames in the one-slot latest-frame buffer.
- `cargo fmt --check`: BLOCKED-WAIVED; formatter unavailable and system
  installation is prohibited.
- Dependency maintenance cadence: NOT VERIFIED.

## 6. Acceptance matrix

| Requirement | Status | Evidence |
|---|---|---|
| Current session is usable X11 | PASS | `xdpyinfo` and real capture test |
| Real screen frame, dimensions, format, stride, timestamp | PASS | Test evidence output |
| Multi-display metadata | PARTIAL | Xinerama enumeration implemented; current machine has one display |
| Bounded latest-frame policy | PASS | Single-slot buffer replacement test |
| Pause/resume and typed failures | PASS | Real capture test |
| Ten-minute continuous capture | PASS | 600.235-second test |
| No root or frame persistence | PASS | User process; in-memory frame only |
| Build and tests | PASS | Workspace build/test commands |
| Dependency license/API check | PASS | Local manifest and API inspection |
| Dependency maintenance status | NOT VERIFIED | External registry request denied |

## 7. Risks and open issues

- Xinerama enumeration is implemented, but only one physical output was
  available for this test.
- Dependency maintenance cadence remains unverified.
- Measured FPS is an environment-specific observation, not a performance claim.
- Formatter remains BLOCKED-WAIVED as recorded in P1.

## 8. Git state

Project-local repository on `master`, no commits. P1/P2 files are untracked.

## 9. Next stage

P3 will implement AT-SPI access on the audited user D-Bus session. It must not
read or persist password-field text.
