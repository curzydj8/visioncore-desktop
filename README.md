# VisionCore Desktop

VisionCore Desktop is a local Linux desktop perception project. Its API is
designed for loopback use; it does not automate mouse or keyboard input, upload
screen content, or persist raw screen frames.

## Delivery status

The workspace contains 11 Rust crates, real X11 capture, AT-SPI traversal,
traditional vision, local Tesseract OCR, fusion/tracking/storage, bounded
runtime components, authenticated Axum routes, and privacy controls. These
capabilities have unit and integration coverage; the X11 capture test was also
run continuously for ten minutes.

**Version 2.0.0 (2026-12-16):** `visioncore-app` is a resident service
(control worker, optional X11 capture when DISPLAY is set, metrics/health
sync, graceful shutdown) on port 8766, parallel to till-core on 8765,
measured on-device at 15.0 FPS capture (was 2.722). It requires
`VISIONCORE_TOKEN` (>=32 bytes) in the environment; binds are restricted to
loopback + Tailscale CGNAT. The `voice/` realtime meeting voice pipeline
(VAD turn detection, local ASR/TTS, barge-in, AV-sync event log, HTTP :8767)
ships in this release. See [CHANGELOG](CHANGELOG.md),
[upgrade notes](docs/upgrade/UPGRADE_2026-12-15.md) and
[voice README](voice/README.md). Accessibility/vision/OCR workers are not
yet spawned by the resident service (health reports `not_started`). See
[known limitations](docs/KNOWN_LIMITATIONS.md).

## Workspace

The workspace is split into focused crates under `crates/`. Run from this
directory:

```sh
cargo build --workspace
cargo test --workspace
```

The P13 build and workspace test suite passed with Rust/Cargo 1.93.1. One
ten-minute X11 capture test is intentionally ignored by the normal suite and
was run separately. `cargo fmt --check` is BLOCKED-WAIVED because `rustfmt` is
unavailable; it was not installed.

The application reads `config/default.toml` by default. Set
`VISIONCORE_CONFIG` to select another TOML file. Configuration rejects unknown
keys and bind addresses outside loopback + Tailscale CGNAT. See [configuration](config/README.md)
and [operations](docs/OPERATIONS.md). Running the application starts the
service on the configured loopback address (default 127.0.0.1:8766).

## Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [API contract](docs/API.md)
- [Security and privacy](docs/SECURITY.md)
- [Local Agent integration](docs/AGENT_INTEGRATION.md)
- [Performance evidence](docs/PERFORMANCE.md)
- [Test report](docs/TEST_REPORT.md)
- [Known limitations](docs/KNOWN_LIMITATIONS.md)
- [Stage reports](docs/stages/)
- [P0 environment audit](../docs/AUDIT_REPORT.md), [dependency matrix](../docs/DEPENDENCY_MATRIX.md),
  and [risk register](../docs/RISK_REGISTER.md) (workspace-level reports outside this Git repository)
- [Final delivery report](docs/FINAL_REPORT.md)

All crate packages declare version `2.0.0` via the workspace package
version.
