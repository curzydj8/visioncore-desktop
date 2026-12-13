# P12 Full Test and Stability Report

## 1. Stage status

**PARTIAL** — the required 10-minute real X11 capture test passed, and the
workspace build and full test suite passed. The 30-minute complete-service test
and most interactive application scenarios were not run because the application
lifecycle is not wired and the occupied port 8765 was intentionally left
untouched.

## 2. Environment and prerequisites

- Active session: X11, one 1024x768 display, RGBA8, stride 4096.
- AT-SPI was available. The live snapshot found a file manager, but no browser
  or text editor; application-specific interactions were not performed.
- Rust/Cargo 1.93.1 was available.
- P11 was PARTIAL; progression to P12 was explicitly authorized by the owner.
- Tests used the real X11 session where stated; no frame was written to disk.
- No request was sent to port 8765 and no service was left running.

## 3. Modified files

- Added `docs/stages/P12_REPORT.md`.
- No code, configuration, or dependency files were changed in P12.
- No files were deleted.

## 4. Executed commands

- `cargo test -p visioncore-capture captures_continuously_for_ten_minutes_without_persisting_frames -- --ignored --nocapture --test-threads=1`
- `cargo build --workspace`
- `cargo test --workspace -- --nocapture --test-threads=1`
- `git status --short --branch`

## 5. Actual results

- Ten-minute real X11 capture test: exit 0; elapsed 600.326 seconds; 1,634
  frames; 2.722 frames/second; 1,633 replaced frames; display
  `x11-0-monitor-0`, 1024x768, RGBA8, stride 4096. The test retains only the
  latest frame in a bounded in-memory buffer; it did not persist screen data.
- Workspace build: exit 0.
- Workspace test suite: exit 0; 67 passed, 1 intentionally ignored, 0 failed.
- Existing queue/backpressure and adaptive-controller tests passed. Their
  synthetic load is not evidence of behavior under real high CPU load.
- `cargo fmt --check` remains BLOCKED-WAIVED because `cargo fmt` is unavailable;
  no toolchain or system packages were installed.

## 6. Acceptance matrix

| Scenario / requirement | Status | Evidence |
|---|---|---|
| Browser static page, scroll, and tab switching | NOT TESTED | No browser was present in the observed AT-SPI applications |
| File-manager controls and navigation | NOT TESTED | File manager presence observed; interactions not performed |
| Text-editor content and focus changes | NOT TESTED | No text editor was present |
| Popup creation, window movement, and resizing | NOT TESTED | No interactive window manipulation performed |
| Multi-monitor coordinates and display IDs | NOT TESTED | Only one connected display |
| Continuous capture for at least 10 minutes | PASS | Real X11 stability test, 600.326 seconds |
| Capture interruption and reconnection | PARTIAL | Pause/resume is tested; real backend disconnect/reconnect is not |
| API client disconnect and WebSocket recovery | PARTIAL | Replay/live delivery and expired-history resync are tested; a long-running client disconnect cycle was not tested |
| High-CPU degradation and backpressure | PARTIAL | Synthetic adaptive and bounded-queue tests pass; no real CPU stress run |
| Sensitive-window exclusion/redaction | PARTIAL | Policy and pixel-mask tests pass; no live configured sensitive window was exercised |
| No unbounded queue growth | PASS | Bounded queue and latest-frame replacement tests pass |
| No unbounded memory growth | NOT TESTED | No 30-minute process RSS trend was measured |
| Full functionality stable for at least 30 minutes | NOT TESTED | No integrated VisionCore service lifecycle is available |
| Exit-time resource release | NOT TESTED | Full service startup/shutdown path is not integrated |
| No changes to other system services | PASS | No system configuration or service was changed |

## 7. Risks and open issues

- The application does not start the runtime/API pipeline, preventing a
  meaningful 30-minute full-function stability run.
- Browser, text-editor, window-operation, and multi-monitor coverage is absent
  in this environment or was not safely exercised.
- Capture backend reconnection and lifecycle cancellation remain incomplete.
- Memory growth, real high-load behavior, and shutdown resource release remain
  unverified.
- The observed capture-test replacement count is expected from publishing
  frames into a latest-frame buffer and reading it only once at test end; it is
  not a system-wide dropped-frame-rate measurement.
- Owner authorization waives stage progression gates; it does not change this
  PARTIAL result.

## 8. Git state

- `git status --short --branch`: project-local repository remains on `master`
  with workspace files untracked; no commits were created.
- No files were deleted; port 8765 and system services were untouched.

## 9. Next step

Proceed to P13 under the owner's explicit authorization. Preserve all P12
limitations in the final delivery report and do not describe the 30-minute
stability requirement as met.
