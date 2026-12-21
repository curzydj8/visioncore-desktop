# console

`console` is the multi-device synchronized floating-window console for
VisionCore: one authoritative state on the server, every connected end
(browser, phone, API caller) sees and drives the same chat / content /
camera / voice / panel state in real time. Pure Python standard library,
no third-party dependencies, no external CDN resources in the frontend
(works offline / on a LAN).

Files:

- `server.py` — HTTP + WebSocket (RFC 6455, hand-rolled handshake and
  frame codec) server, authoritative `StateStore`, sync protocol.
- `index.html` — floating-window UI: draggable panels (chat, content,
  camera, voice, api), top-bar panel toggles, mobile stacked layout.
- `test_console.py` — unittest suite (stdlib only).

## Run

```bash
export VISIONCORE_CONSOLE_TOKEN='<choose-a-token>'
python3 server.py                 # binds 127.0.0.1:8772 by default
python3 server.py --host 0.0.0.0 --port 8772
python3 server.py --allow-no-auth # explicit opt-out; otherwise refuses to start
```

Without `VISIONCORE_CONSOLE_TOKEN` and without `--allow-no-auth` the
server refuses to start (exit code 2). Default bind is `127.0.0.1`;
exposing it on a LAN is an explicit `--host` decision. `--allow-no-auth`
is still not "safe because loopback": any web page could otherwise open
`ws://127.0.0.1:8772/ws`, so cross-site `Origin` requests are rejected
(403) on `/ws` and `POST /action` even in no-auth mode; non-browser
clients (no `Origin` header) are unaffected.

Open `http://127.0.0.1:8772/`, paste the token in the top bar, press
连接. The token is kept in `sessionStorage` only.

## Auth

One shared Bearer token (`VISIONCORE_CONSOLE_TOKEN`), compared with
`hmac.compare_digest`.

- HTTP API routes: `Authorization: Bearer <token>` header, or
  `?token=<token>` query (needed for `<img>` camera loads).
- WebSocket: **`?token=<token>` query on `/ws`** (browsers cannot set
  headers on `WebSocket`); the Bearer header is also accepted for
  non-browser clients. This is the chosen scheme; there is no first-frame
  auth.
- `GET /` (the page shell, contains no state) and `GET /health` are
  unauthenticated. Everything else returns `401 {"error":"unauthorized"}`.

## Authoritative state

```json
{
  "chat":    [{"role": "user|assistant|system", "text": "...", "ts": 0.0}],
  "content": {"title": "", "body": ""},
  "panels":  {"chat": true, "content": true, "camera": true, "voice": true, "api": true},
  "voice":   {"state": "idle|listening|speaking", "level": 0.0},
  "camera":  {"on": false, "seq": 0}
}
```

`chat` is capped at the last 200 messages. `camera.seq` increments on
every applied `camera.toggle`. Panel *visibility* syncs across devices;
panel *position* (dragging) is local to each device.

## Sync protocol (WebSocket `/ws`)

On connect the server assigns a `client_id` and sends:

```json
{"type": "snapshot", "seq": 0, "client_id": "<id>", "state": { ... }}
```

Clients send one action per text frame (JSON object, see table below).
The server validates it, applies it to the authoritative state, and
broadcasts to **all** connected clients, including the sender:

```json
{"type": "action", "seq": 1, "origin": "<sender client_id or http origin>",
 "action": { ...normalized action... }, "state": { ...full state... }}
```

- `origin` is always server-assigned for WebSocket clients (a
  client-supplied `origin` is ignored, so it cannot be spoofed); a client
  recognises its own echo by `origin == client_id` and must not re-send
  it. The frontend never applies actions optimistically — it renders the
  broadcast state, which makes echo handling trivially safe.
- `seq` is a monotonic broadcast counter; clients drop messages with
  `seq <= last seen` so a stale duplicate can never overwrite newer state.
- Invalid actions are answered to the sender only with
  `{"type": "error", "error": "..."}`; state is unchanged and the
  connection stays open.
- Ping frames get pong replies; close frames are echoed; fragmented
  text messages are reassembled; binary frames get an error reply.
  Messages over 1 MiB close the connection with code 1009 — rejected
  from the declared length in the frame header, before the payload is
  buffered — protocol errors with 1002, idle timeout (120 s) with 1001.
- DoS bounds: at most 64 concurrent connections (`503` beyond that),
  HTTP request reads time out after 10 s, WS sends time out after 2 s.
  A client whose broadcast send fails is unregistered **and** its socket
  is shut down/closed (no zombie that applies actions but never receives
  broadcasts). The connect snapshot is sent outside the global clients
  lock, so a half-dead new client cannot block broadcast/health.

## Actions

| Type | Fields | Effect |
| --- | --- | --- |
| `chat.send` | `text` (non-empty, ≤4000), `role` optional `user`/`assistant`/`system` (default `user`) | appends `{role, text, ts}` |
| `panel.toggle` | `panel` (one of the five), `visible` optional bool (omitted = toggle) | sets panel visibility on all ends |
| `voice.state` | `state` `listening`/`speaking`/`idle`, `level` optional number 0..1 | sets voice state/level |
| `camera.toggle` | `on` optional bool (omitted = toggle) | sets camera on/off, `seq += 1` |
| `content.set` | `title` (≤500) and/or `body` (≤20000), at least one | sets provided fields |

Anything else (unknown type, wrong field types, out-of-range level, …)
is rejected with `ValueError` in-process, `400` over HTTP, or an `error`
frame over WebSocket. Validation happens before mutation: a rejected
action never partially changes state.

## HTTP API

| Route | Auth | Behaviour |
| --- | --- | --- |
| `GET /` | no | `index.html` |
| `GET /health` | no | `{"ok": true, "clients": n, "camera_provider": bool}` |
| `GET /state` | yes | `{"state": { ... }}` |
| `POST /action` | yes | body = one action JSON (optional `origin` string, default `"http"`); applies + broadcasts like WebSocket; `200 {"ok": true, "origin": ..., "state": ...}`, invalid → `400` |
| `GET /camera/frame` | yes | one JPEG frame from the injected provider; `camera.on` false → `403` (provider not called); no provider / no frame → `503` JSON, never a fake image |
| `GET /camera/stream` | yes | MJPEG `multipart/x-mixed-replace; boundary=frame`; `camera.on` false → `403`, turning it off mid-stream ends the stream; provider missing or first frame `None` → `503` JSON; stream lifetime capped at 300 s |

Unknown paths → `404` JSON; wrong method → `405` JSON.

## Camera provider injection

The camera module plugs in by passing a callable; console itself has no
camera and says so (`503`) until one is injected:

```python
import server

def frame_provider():
    """Return JPEG bytes, (bytes, content_type), or None if no frame."""
    return grab_jpeg_from_camera()   # or None

srv = server.make_server(port=8772, token="...", frame_provider=frame_provider)
srv.serve_forever()
```

`frame_provider` is called per frame; returning `None` ends an MJPEG
stream and makes `/camera/frame` answer `503`. The `camera.on` state is
a privacy switch enforced server-side: while off, frame/stream answer
`403` without calling the provider, and toggling off ends a live stream. The frontend loads
`/camera/stream` in an `<img>` and degrades to 1 fps `/camera/frame`
polling if the stream errors; if that also fails it shows an explicit
"camera unavailable" message instead of a placeholder image. The feed
only runs while `camera.on` is true and the camera panel is visible.

## Frontend notes

- Five floating panels, draggable by their headers on desktop
  (pointer events), stacked full-width at ≤760px. Top-bar buttons toggle
  panels via `panel.toggle`, so hiding a panel hides it on every end;
  the top bar itself never hides, so panels can always be reopened.
- Voice: state buttons + a manual level slider (labelled as manual /
  externally injected, not real pickup) sync `voice.state`. Web Speech
  API is used only when present: `SpeechRecognition` results are sent as
  `chat.send` with `listening`/`idle` state sync — the panel explicitly
  warns that in Chrome etc. recognition sends microphone audio to the
  browser vendor's cloud (audio leaves the machine, not local
  recognition). `speechSynthesis`
  reads the last assistant message with `speaking`/`idle` sync. When the
  browser lacks them, the buttons are disabled and the panel says so
  explicitly — no fake voice behaviour.
- Reconnects automatically with backoff; user text is rendered via
  `textContent` (no HTML injection from chat/content).

## Python API

```python
compute_accept_key(key) -> str                 # RFC 6455 accept value
encode_frame(data, opcode=0x1, fin=True, mask_key=None) -> bytes
parse_frame(data) -> (fin, opcode, payload, consumed) | None  # None = incomplete
make_initial_state() -> dict
StateStore().snapshot() -> dict                # deep copy
StateStore().apply(action, origin) -> dict     # broadcast msg; ValueError if invalid
make_server(host="127.0.0.1", port=8772, token=None,
            allow_no_auth=False, frame_provider=None, index_path=None)
main(argv=None) -> int
```

## Running tests

```bash
python3 -m unittest test_console -v
```

40 tests. Covers frame codec round-trips (sizes 0…65536, masked/unmasked),
incomplete/protocol-error parsing, RFC 6455 accept-key example, state
actions + invalid-action rejection, HTTP auth `401`, camera `403` while
off / `503` without provider / frame+stream with an injected provider,
WebSocket handshake + snapshot, two-client broadcast with origin,
HTTP→WS broadcast, ping/pong, close, fragmented messages, and
2026-12-22 P1 regressions: camera-off privacy gate (incl. mid-stream),
cross-site Origin rejection (incl. `--allow-no-auth`), declared-length
1009, connection cap, HTTP/WS read timeouts, bounded stream lifetime,
broadcast zombie close, snapshot send outside the global lock, Web
Speech cloud disclosure in `index.html`.

## Known limits (honest)

- Not yet verified in a real browser or on the ai machine (it was off);
  frontend verified by syntax check + local HTTP smoke only. Web Speech
  behaviour depends on the browser and was not exercised.
- Single shared token, no per-user identity; `?token=` can land in logs —
  keep the default loopback bind or put it behind a trusted network.
- State is in-memory only; restart resets chat/content/panels.
- Unmasked client frames are accepted (browsers always mask); no
  permessage-deflate or other extensions.

Core code (sync protocol / WebSocket server) generated by Astra
(gpt-6.3-astra) via the AIPOCH gateway; integrated, fixed, frontend and
tests by till.
