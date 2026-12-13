# Operations

## Current operational state

VisionCore is not currently an installable or continuously running service.
`visioncore-app` loads and validates configuration, initializes logging, and
exits. It does not construct runtime state, launch capture workers, create an
API token, or bind a socket. Do not interpret a successful `cargo run` as a
running service.

The default API port is 8765, which was found occupied by an unrelated process
during the P0 audit. Do not bind to, probe, stop, or otherwise alter that
listener. Integration tests bind to OS-assigned ephemeral `127.0.0.1` ports.

No system service, autostart entry, firewall rule, or desktop setting is
created or required by the current workspace.

## Workspace verification

From `visioncore-desktop/`, with a compatible Rust toolchain and required
runtime libraries already available:

```sh
cargo build --workspace
cargo test --workspace
```

The ten-minute live X11 test is ignored by default. Its evidence and command
are recorded in [TEST_REPORT.md](TEST_REPORT.md). `cargo fmt --check` could not
be run because `rustfmt` is unavailable in the audited environment; no
installation was attempted.

## Configuration

The app reads `config/default.toml` relative to its working directory. Set
`VISIONCORE_CONFIG` to choose another file. Do not place API tokens or other
secrets in this TOML; the current schema has no token field. See
[configuration details](../config/README.md).

## Future service startup requirements

Before a service can be safely run, the application must wire the runtime,
privacy-filtered initial state, API token provisioning, cancellation and
shutdown, capture reconnection, and listener conflict handling. Any future
listener must remain loopback-only, check the selected port before startup,
and must not affect existing services. These are implementation requirements,
not instructions to start a service now.
