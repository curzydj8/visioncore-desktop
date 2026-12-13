# VisionCore Desktop API

The API is implemented with Axum and must be served only on a loopback socket.
The implementation does not start a listener automatically. Startup code must
load the API token, validate configuration, then call `serve_on`; it rejects
non-loopback addresses before binding. Binding an occupied port returns the
operating-system error without replacing the existing listener.

Every endpoint requires `Authorization: Bearer <token>`. Tokens are supplied
to `ApiState` by the runtime, are never included in responses or logs, and must
contain at least 32 bytes. JSON responses include a local-time RFC 3339
`timestamp`. Request URIs are limited to 2048 bytes, page sizes to 1000 items,
event history to the latest 10000 entries, and WebSocket messages to 16 KiB.
Public HTTP routes do not accept request bodies.
At most 32 WebSocket clients can be active.

## REST routes

| Method | Path | Behavior |
|---|---|---|
| GET | `/api/v1/health` | Service and component status |
| GET | `/api/v1/metrics` | Capture, tracking, and event counters |
| GET | `/api/v1/displays` | Current display metadata |
| GET | `/api/v1/desktop/snapshot` | Structured displays, windows, and objects |
| GET | `/api/v1/windows` | Window list |
| GET | `/api/v1/windows/active` | Active window or `404` |
| GET | `/api/v1/objects?limit=1000` | Bounded object list |
| GET | `/api/v1/objects/{id}` | Object details |
| GET | `/api/v1/objects/{id}/history?after=0&limit=1000` | Object event history |
| GET | `/api/v1/events?after=0&limit=1000` | Event history after a sequence |
| POST | `/api/v1/control/pause` | Pause through the runtime control channel |
| POST | `/api/v1/control/resume` | Resume through the runtime control channel |
| POST | `/api/v1/control/clear-cache` | Clear runtime-only caches |

If requested history has expired, the API responds `409` with
`{"error":"RESYNC_REQUIRED", ...}`. Control operations require a live runtime
acknowledgement; disconnected or non-responsive runtime control returns
`503`, never a success-shaped response. These endpoints do not perform desktop
input.

## WebSocket

`GET /api/v1/events` also upgrades to WebSocket. The server first sends a
`snapshot` message containing `snapshot_version` and `latest_sequence`. The
client then sends `{"last_sequence": 123}`; the server replays available
events and streams subsequent events. Query parameter `after` is used if the
client does not send its initial sequence within five seconds.

Event names are normalized to the public `object.*` form. If requested history
has expired or a slow client overruns the bounded broadcast queue, the server
sends `resync_required` and closes the stream. Heartbeat pings are sent every
30 seconds; sends that block for more than five seconds close the client.

## till-core compatibility paths

The paths `/health`, `/windows`, and `/snapshot` return the corresponding
structured API data.

- `GET /elements?max=800` queries the live AT-SPI tree. `max` is bounded to
  1–800; the response includes `available`, `applications`, `elements`,
  `issues`, and `truncated`. If AT-SPI is unavailable, the response says
  `available: false` with a reason. Password-role names are omitted by the
  accessibility provider.
- `GET /screen/text` captures the live X11 desktop, scans AT-SPI for sensitive
  bounds, masks those pixels, and runs local Tesseract OCR (`chi_sim+eng`). Its
  JSON includes the OCR text, word bounds/confidences, and timestamp. It returns an
  explicit `503` if capture, OCR, or a complete sensitive-region scan is
  unavailable; it does not return unredacted OCR as a fallback.
- `GET /screen.png` returns the live X11 desktop as PNG with `Cache-Control:
  no-store`. Sensitive AT-SPI bounds are masked before encoding. Screen
  dimensions are bounded to 16,777,216 pixels and PNG output to 64 MiB.

The screen endpoints use a separately bounded AT-SPI scan of up to 4096
elements at depth 32. If that scan is truncated, has traversal errors, or finds
a sensitive element without bounds, the screen response fails closed with a
timestamped error rather than risking disclosure. These screen endpoints run
capture, accessibility, OCR, and PNG encoding on Tokio's blocking pool; they
do not persist raw frames. OCR or AT-SPI may make these requests slower than
the cached structured snapshot routes.

## Local examples

Set `VISIONCORE_API_TOKEN` using the runtime's secure configuration mechanism;
do not put a real token in shell history or reports.

```sh
curl -H "Authorization: Bearer $VISIONCORE_API_TOKEN" \
  http://127.0.0.1:8765/api/v1/health
curl -H "Authorization: Bearer $VISIONCORE_API_TOKEN" \
  "http://127.0.0.1:8765/api/v1/events?after=0&limit=100"
```

The existing machine port 8765 listener is unrelated and must not be used for
VisionCore testing. Integration tests bind only to an OS-assigned ephemeral
loopback port. Live compatibility-route tests exercise `/elements`,
`/screen/text`, and `/screen.png` on an ephemeral loopback socket and inspect
only response shape, metadata, and PNG validity; they do not print OCR text or
save screen frames.

See [AGENT_INTEGRATION.md](./AGENT_INTEGRATION.md) for a read-only Muse/Agent
workflow covering health, snapshots, object details, WebSocket resume, and
resynchronization.
