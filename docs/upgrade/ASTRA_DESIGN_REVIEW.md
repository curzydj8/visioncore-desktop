## Verdict

**Proceed with the upgrade.** The design closes the main product gap: the Rust process currently has no long lived lifecycle. Keep the Rust service isolated on **loopback port 8766**, preserve till core on **8765**, and make headless startup a supported mode.

The capture target should be treated as a pacing and throughput goal. A 10–30 FPS target cannot be guaranteed until X11 capture, hashing, encoding, and downstream processing are measured independently.

## P0 risks

1. **Authentication policy ambiguity**

   Define whether `/health` requires the bearer token. The proposed integration test implies that it does. Apply one shared auth layer to both compatibility routes and `/api/v1/*`, with an explicit local readiness exception only if operational tooling requires it.

2. **Port collision and service isolation**

   Default Rust binding to `127.0.0.1:8766`. Do not modify, probe, or proxy till core on `8765`. Startup should fail clearly if `8766` is occupied.

3. **Shutdown races**

   Use one cancellation source shared by Axum, capture, OCR, accessibility, metrics, and the control worker. Shutdown must stop producers before dropping channels, then await task handles with a bounded timeout.

4. **Task failure becoming invisible**

   A worker panic or early return must be reported through structured logs and reflected in runtime health. Decide which failures are fatal:

   - API or control worker failure: process failure.
   - X11 capture failure when `DISPLAY` is unavailable: degraded mode.
   - X11 capture failure after startup: degraded health plus retry or controlled shutdown.
   - Accessibility and OCR failure: degraded subsystem status.

5. **Privacy and frame lifetime**

   Do not let frame buffers outlive the privacy decision that authorized them. Use ownership or reference counting with an explicit bounded queue. A “skip clone” optimization must not create mutable aliasing or retain stale sensitive frames.

6. **FPS optimization scope**

   Hashing every full frame may consume enough CPU to erase the gain. Measure:

   - X11 capture time
   - frame copy time
   - hash time
   - queue wait time
   - OCR and vision processing time

   Prefer a latest-frame buffer with buffer reuse and frame metadata or damage information. Use a cheap sampled hash initially, with collision risk documented and acceptable for deduplication only.

7. **Signal portability**

   Implement Ctrl-C and SIGTERM through Tokio signal handling, with Unix-specific SIGTERM code isolated behind `cfg(unix)`. Systemd must receive a clean exit status and restart behavior must be explicit.

## Concrete module split

### `visioncore-app`

- `main.rs`
  - load and validate config
  - resolve token from `VISIONCORE_TOKEN`
  - create cancellation/shutdown coordinator
  - construct shared state
  - spawn workers
  - bind `127.0.0.1:8766`
  - run Axum server
  - coordinate shutdown and exit status

- `startup.rs`
  - startup sequencing
  - optional subsystem decisions
  - listener creation
  - startup error classification

- `shutdown.rs`
  - cancellation token
  - Ctrl-C and SIGTERM listeners
  - ordered task shutdown
  - bounded joins and final status

- `supervision.rs`
  - task handles
  - worker exit reporting
  - fatal versus degraded failure policy

### `visioncore-api`

- `state.rs`
  - `ApiState`
  - runtime status and metrics snapshots
  - privacy policy and control sender

- `auth.rs`
  - bearer token extraction
  - constant-time token comparison
  - route layer or middleware
  - explicit tests for missing, invalid, and valid tokens

- `router.rs`
  - compatibility routes
  - `/api/v1/*`
  - health and readiness responses
  - graceful server integration

### `visioncore-runtime`

- `lifecycle.rs`
  - worker start/stop contracts
  - cancellation handling
  - worker status reporting

- `capture.rs`
  - X11 capture loop
  - target FPS pacing
  - latest-frame storage
  - buffer reuse
  - deduplication hash
  - capture metrics

- `vision.rs`
  - `run_vision_worker`
  - adaptive load behavior
  - frame consumption policy

- `ocr.rs`
  - `run_ocr_worker`

- `accessibility.rs`
  - `run_accessibility_snapshot`
  - snapshot interval and retry behavior

- `control.rs`
  - control signal receiver
  - pause, resume, refresh, shutdown semantics

- `metrics.rs`
  - counters and gauges
  - sync/export into `ApiState`

- `buffer.rs`
  - bounded latest-value frame channel
  - reusable frame storage
  - ownership and privacy lifetime rules

### `visioncore-config`

Add explicit fields with defaults:

- bind address, default `127.0.0.1`
- port, default `8766`
- target FPS
- accessibility interval
- worker shutdown timeout
- capture enabled or auto-detect behavior
- token source policy

Avoid storing the token in serialized diagnostics or logs.

### Deployment documentation

- `deploy/visioncore.service`
  - user service
  - `EnvironmentFile` support
  - `Restart=on-failure`
  - loopback binding
  - stop timeout
  - journal logging

- `docs/rollback.md`
  - stop and disable Rust service
  - restore previous unit or binary
  - verify till core remains on `8765`
  - validate token and config rollback

## Acceptance criteria

### Lifecycle and deployment

- Starting with `VISIONCORE_TOKEN` and no `DISPLAY`:
  - binds `127.0.0.1:8766`
  - serves authenticated API routes
  - reports capture as unavailable or degraded
  - exits cleanly on Ctrl-C and SIGTERM

- Starting with `DISPLAY`:
  - starts capture, accessibility, control, metrics, and API tasks
  - logs each subsystem’s startup result
  - keeps the process alive until shutdown

- Till core on `8765` remains reachable and unchanged.

- Port collision, missing token, and invalid configuration produce actionable startup errors.

### API and security

- `/health` returns success with the valid bearer token.
- Missing and invalid tokens receive `401`.
- Token comparison does not log secrets.
- Health output exposes service version, degraded subsystem state, and useful worker metrics without exposing captured content.

### Runtime behavior

- Shutdown propagates to every worker.
- No worker remains running after the shutdown timeout.
- Worker panic or unexpected exit is observable and classified.
- Privacy policy is applied before frame publication and before API exposure.
- Frame buffering remains bounded under consumer backpressure.

### Capture performance

- `target_fps` is configurable and enforced by pacing.
- Metrics report captured, published, skipped, dropped, and processed frames.
- Unchanged frames are skipped using the selected hash or damage strategy.
- Benchmark evidence shows copy, hash, capture, and processing costs separately.
- The implementation does not claim the 10–30 FPS target unless measured on the supported X11 environment.

### Tests

- Integration test starts the server on an ephemeral loopback port.
- Tests cover valid, missing, and invalid token behavior for `/health`.
- Test verifies graceful shutdown and task termination.
- Headless startup test confirms the API remains available without `DISPLAY`.
- Existing 67 tests continue to pass.
