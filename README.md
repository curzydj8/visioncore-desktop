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

**Update 2026-12-15:** `visioncore-app` is now a resident service (control
worker, optional X11 capture when DISPLAY is set, metrics/health sync,
graceful shutdown) listening on loopback port 8766, parallel to till-core on
8765. It requires `VISIONCORE_TOKEN` (>=32 bytes) in the environment. See
[upgrade notes](docs/upgrade/UPGRADE_2026-12-15.md). Several full-system
requirements remain PARTIAL or NOT TESTED (on-device FPS and live AT-SPI
through the new service pending). See
[known limitations](docs/KNOWN_LIMITATIONS.md) and the [final delivery report](docs/FINAL_REPORT.md).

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
keys and non-loopback bind addresses. See [configuration](config/README.md)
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

All crate packages currently declare version `0.1.0`. No Git commit was
created; the project-local repository has no commits.
