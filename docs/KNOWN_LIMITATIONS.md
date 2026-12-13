# Known Limitations

## Service lifecycle and runtime integration

- `visioncore-app` validates configuration and exits; it does not start the
  capture/runtime/API pipeline or a listener.
- Runtime workers, API state, live metrics, configuration privacy policy, and
  application shutdown are not wired end-to-end.
- API routes work when a caller constructs `ApiState`; tests use ephemeral
  loopback listeners only.
- Do not use the already-occupied port 8765 listener for VisionCore.

## Capture and platform coverage

- Only X11 capture has been implemented and exercised. Wayland is NOT TESTED.
- The available desktop had one 1024x768 display; multi-monitor behavior is
  NOT TESTED.
- The ten-minute live capture test observed 2.722 FPS in this environment,
  below the specification target range of 10-30 FPS.
- Capture disconnect retry/recovery is not implemented.

## Recognition and application coverage

- The live AT-SPI snapshot was bounded and truncated. Browser and text-editor
  applications were not available; file-manager presence was observed, but
  its interactive controls were not validated.
- Live OCR accuracy on desktop content is NOT TESTED. OCR was verified with a
  synthetic fixture only.
- Visual outputs are candidates, not confirmed semantic controls.
- Live sensitive-window filtering was not exercised with an actual configured
  private window. Filtering requires runtime window state.

## API, reliability, and performance

- Runtime performance metrics are not fully connected to `/api/v1/metrics`.
- No 30-minute full-service stability, sustained real high-CPU, memory-growth,
  or shutdown-resource-release test was completed.
- The Agent example documents the API contract; no persistent service was
  available for an end-to-end Agent session.
- WebSocket replay/live delivery and resync are tested, but prolonged
  disconnect/reconnect behavior has not been established.
- Specification latency, throughput, queue, and event-loss targets remain
  unverified. Synthetic fixture numbers are not product benchmarks.

## Delivery and tooling

- `cargo fmt --check` is BLOCKED-WAIVED because `rustfmt` is unavailable;
  no system installation was performed.
- The workspace package versions are `0.1.0`; there is no release commit.
- No commit was created. The project-local repository has untracked workspace
  files.
- The P0 audit and its dependency/risk reports are workspace-level files
  outside this project-local Git repository.
