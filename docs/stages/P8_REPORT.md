# P8 REST and WebSocket API Report

## 1. Stage status

**PARTIAL** — the three till-core compatibility routes now return live data in
the current X11 session, and all versioned routes remain implemented. P8 is
still partial because runtime metrics are not yet wired into
`/api/v1/metrics`, and application lifecycle integration is incomplete. The
owner waived the P8-PASS prerequisite for progression; this is a gate waiver,
not a PASS.

## 2. Environment and prerequisites

- P7 was PASS.
- Current desktop testing used X11 at 1024×768 with AT-SPI and local Tesseract
  (`chi_sim`, `eng`) available.
- Added Axum 0.8.9 (MIT, Rust 1.80), Chrono 0.4.46 (MIT/Apache-2.0, Rust
  1.62), Futures Util 0.3.34 (MIT/Apache-2.0, Rust 1.71), Subtle 2.6.1
  (BSD-3-Clause), Tower 0.5.3 (MIT, Rust 1.64), and the test-only
  Tokio-Tungstenite 0.29.0 (MIT, Rust 1.63).
- Added `png` 0.18.1 (MIT OR Apache-2.0, Rust 1.73 minimum), a pure-Rust PNG
  encoder/decoder dependency for screen responses and validation. It is
  compatible with the workspace MSRV (Rust 1.85) and needs no OS library.
  Registry metadata was inspected; an independent maintenance audit was not
  performed. Reusing an installed system `libpng` was an alternative, rejected
  to avoid system coupling.
- These are Rust dependencies; no system package or toolchain installation was
  performed. Their current registry metadata was inspected; independent
  long-term maintenance audits were not performed.
- The default configuration remains `127.0.0.1:8765`. The existing listener on
  that port was not contacted or changed.

## 3. Modified files

- Updated workspace `Cargo.toml` and `Cargo.lock`, plus API and OCR crate
  manifests.
- Updated `crates/visioncore-api/src/lib.rs` to connect live X11 capture,
  AT-SPI, local OCR, sensitive-region masking, and PNG encoding to `ApiState`.
- Updated `crates/visioncore-accessibility/src/lib.rs` to report descendants
  beyond a traversal depth limit.
- Updated `crates/visioncore-ocr/src/lib.rs` to serialize OCR results.
- Updated `docs/API.md`, this report, and the related P3 report evidence.
- No files were deleted.

## 4. Commands

- `cargo info axum`
- `cargo info chrono`
- `cargo info futures-util`
- `cargo info subtle`
- `cargo info tokio-tungstenite`
- `cargo info tower`
- `cargo info png`
- `tesseract --list-langs`
- `cargo test -p visioncore-api till_core_routes_serve_live_data_on_ephemeral_loopback -- --nocapture --test-threads=1`
- `cargo build --workspace`
- `cargo check --workspace`
- `cargo test --workspace -- --nocapture --test-threads=1`
- `cargo fmt --check`

## 5. Actual results

- Workspace build: exit 0.
- Workspace build and check: exit 0.
- Workspace tests: exit 0; 61 passed, 1 intentionally ignored, 0 failed.
- API tests: 13 passed, including authenticated ephemeral-loopback requests
  that received live `/elements`, `/screen/text`, and `/screen.png` responses.
  The PNG response decoded successfully; response data was not saved and OCR
  text was not logged.
- The first screen-route attempt correctly returned `503
  ACCESSIBILITY_INCOMPLETE` when the redaction scan used the public 800-element
  limit. The screen-only scan was raised to a separate bounded 4096 elements;
  the retried live integration passed.
- Live `/elements?max=800` evidence: 13 applications, 800 elements, 0 issues,
  and `truncated=true` at that public limit. Screen endpoints use a separately
  bounded 4096-element, depth-32 scan and fail closed if it is incomplete.
- `tesseract --list-langs`: `chi_sim`, `eng`, and `osd` were available.
- Tests bound only OS-assigned `127.0.0.1` ports. No service remains running.
  Port 8765 was not contacted or bound; a `curl` test against that occupied
  port was not run.
- `cargo fmt --check`: BLOCKED-WAIVED; `rustfmt` is unavailable and was not
  installed.

## 6. Acceptance matrix

| Requirement | Status | Evidence |
|---|---|---|
| Versioned REST routes in the specification | PASS | Router and authenticated integration tests |
| Loopback-only bind and port conflict handling | PASS | `serve_on` validates before bind; kernel bind reports conflicts |
| Token authentication and token-free responses/logging | PASS | Bearer middleware and unauthorized tests |
| WebSocket auth, replay, sequence, and resync | PASS | Real ephemeral WebSocket integration test |
| Heartbeat, bounded clients/messages, slow-client handling | PASS | Semaphore, frame limits, bounded channel, send timeout |
| Control operations do not perform desktop input | PASS | Bounded runtime command channel |
| Till-core `/health`, `/windows`, `/snapshot` compatibility | PASS | Shared response handlers and integration tests |
| Till-core `/elements` | PASS | Authenticated live AT-SPI response; bounded results report truncation |
| Till-core `/screen/text` | PASS | Live X11 capture, sensitive-bound masking, and local OCR returned JSON |
| Till-core `/screen.png` | PASS | Live redacted PNG returned `image/png`, decoded, and marked `no-store` |
| Sensitive regions excluded from screen outputs | PARTIAL | Synthetic masking and current live routes passed; scan is bounded and fails closed if incomplete |
| Runtime performance metrics available at `/api/v1/metrics` | PARTIAL | Current API metrics expose counters, but runtime percentiles/queues/resources are not connected |
| API documentation | PASS | `docs/API.md` |
| Build and workspace tests | PASS | Commands and counts above |
| Live test on port 8765 | NOT TESTED | Existing unrelated listener must remain untouched |

## 7. Risks and open issues

- `GET /elements?max=800` can return `truncated=true`; screen routes use a
  larger but still bounded redaction scan and fail closed on truncation or
  AT-SPI traversal errors.
- Screen endpoints run capture, accessibility, OCR, and PNG encoding on Tokio's
  blocking pool. The three-route integration took about 25 seconds; this is not
  a performance target.
- `/api/v1/metrics` and application lifecycle integration remain P9 work.
- `rustfmt` remains BLOCKED-WAIVED under the no-install constraint.

## 8. Git state

- Branch: `master`; no commits.
- Project files remain untracked in the project-local repository.
- Changes are limited to API implementation/manifests, the API documentation,
  stage reports, and the workspace dependency lockfile.

## 9. Next stage

Proceed to P9 under the owner's explicit gate waiver. P9 must connect bounded
runtime metrics and lifecycle state without starting the service on port 8765.
