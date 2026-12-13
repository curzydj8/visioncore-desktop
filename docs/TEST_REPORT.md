# Test Report

## Environment and test safety

Tests ran in the audited Linux X11/XFCE user session with Rust/Cargo 1.93.1.
The X11 tests used the real 1024x768 display where noted. Route integration
tests bound only to ephemeral loopback ports. No test contacted or bound port
8765, persisted screen frames, or printed OCR text. No system configuration
was changed.

## Final P13 workspace verification

| Command | Result |
|---|---|
| `cargo build --workspace` | PASS, exit 0 |
| `cargo test --workspace -- --nocapture --test-threads=1` | PASS, exit 0; 67 passed, 1 intentionally ignored, 0 failed |
| `cargo fmt --check` | BLOCKED-WAIVED; `cargo fmt` unavailable and not installed |

The full suite included 16 API tests, including live compatibility routes over
ephemeral loopback, and the WebSocket replay/live-delivery test. It also
included live X11 capture and AT-SPI tests. The ignored test is the separate
ten-minute capture test, which was run explicitly as part of P12.

## Ten-minute capture gate

Command:

```sh
cargo test -p visioncore-capture captures_continuously_for_ten_minutes_without_persisting_frames -- --ignored --nocapture --test-threads=1
```

Result: exit 0; 600.326 seconds; 1,634 frames at 2.722 frames/second; 1,633
replacements in a latest-frame buffer; one X11 display, 1024x768, RGBA8,
stride 4096. The test consumes only the final latest frame, so replacements
are not an end-to-end frame-loss rate. No frame was saved.

## Coverage highlights

- API auth, loopback-only binding, route shape, sensitive-window policy,
  screen redaction, bounded limits, WebSocket replay, and resync behavior are
  covered by tests. Live route checks inspect response structure and PNG
  validity, not screen content.
- Accessibility tests connected to the real AT-SPI tree; the latest observed
  scan reported 14 applications, 212 elements, 0 issues, and
  `truncated=true`. A file manager was present; browser and text-editor
  applications were not.
- Runtime queue bounds and adaptive-control behavior are unit-tested with
  synthetic inputs. They are not real high-CPU or end-to-end service tests.
- OCR was tested against an artificial fixture. Live desktop OCR accuracy was
  not measured.
- SQLite persistence and tracking tests use metadata-only synthetic records.

## Explicitly untested

- 30-minute full-service stability, memory growth over a full service run, and
  application shutdown resource release.
- Real capture disconnect/reconnect.
- Browser scrolling/tab changes, editor focus/text changes, popup behavior,
  window move/resize, and multi-monitor behavior.
- Live configured sensitive-window exclusion.
- Real high-CPU degradation, sustained event-loss rate, and service queue/OCR
  backlog.

See [stage reports](stages/) and [known limitations](KNOWN_LIMITATIONS.md) for
stage-specific evidence.
