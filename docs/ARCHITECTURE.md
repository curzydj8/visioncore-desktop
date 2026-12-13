# Architecture

The Cargo workspace is divided by responsibility. Public data types and
validation live in `visioncore-common`; screen pixels are not part of public
JSON objects.

| Crate | Responsibility | Current boundary |
|---|---|---|
| `visioncore-common` | Shared bounds, frames, objects, events, confidence, and errors | Common model used by the other crates |
| `visioncore-capture` | Real X11 capture, display metadata, pause/resume, latest-frame buffer | Tested on the current X11 session; reconnect supervision is not implemented |
| `visioncore-accessibility` | AT-SPI connection and bounded tree traversal | Reports unavailable/truncated states; skips password-role names |
| `visioncore-vision` | Traditional image analysis and ROI operations | Returns candidates, not confirmed UI controls |
| `visioncore-ocr` | Local Tesseract invocation, result parsing, and bounded cache | Synchronous engine calls; callers must keep it off critical paths |
| `visioncore-fusion` | Source-aware observation association and conflict retention | Requires explicit association keys; does not merge by coordinates alone |
| `visioncore-tracking` | Stable IDs, state transitions, and history | Uses the metadata store; ambiguous matches remain explicit |
| `visioncore-memory` | SQLite metadata and bounded event history | Stores metadata, not frames |
| `visioncore-runtime` | Bounded queues, adaptive scheduling signals, worker utilities, and metrics | Components are not connected to the application lifecycle |
| `visioncore-api` | Authenticated Axum REST/WebSocket routes and till-core compatibility paths | `ApiState` accepts runtime data and capabilities; caller must construct it and start the listener |
| `visioncore-app` | Configuration validation and logging initialization | Currently exits after configuration validation; it does not start the service |

The intended pipeline is capture and AT-SPI acquisition, candidate analysis and
OCR, source-aware fusion, object tracking/storage, then REST/WebSocket
publication. The crates provide these responsibilities, but end-to-end
application orchestration remains incomplete. Consequently, successful
component tests do not imply that a persistent desktop service is available.

## Safety and data flow

- The API accepts loopback listener addresses only and requires bearer
  authentication.
- Screen compatibility routes capture on demand and redact bounded sensitive
  AT-SPI bounds before returning OCR text or PNG.
- Incomplete redaction scans fail closed.
- Raw screen frames are kept in memory and are not written to disk.
- No mouse or keyboard input controls or external upload client are provided.
- Every queue is bounded; latest-frame replacement avoids retaining stale
  frames.

See [API](API.md), [security](SECURITY.md), and
[known limitations](KNOWN_LIMITATIONS.md) for precise behavior and gaps.
