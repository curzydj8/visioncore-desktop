# VisionCore API — mic / camera / console (2026-12-22)

Local development round; ai machine was off. Everything below is
mock/fake-binary verified only — real microphone, camera, browser and
multi-device behavior are NOT yet verified on hardware.

## console (multi-device sync, floating-window UI)

Run: `VISIONCORE_CONSOLE_TOKEN=<token> python3 modules/console/server.py`
(default `127.0.0.1:8772`; no token + no `--allow-no-auth` = refuse start).

Auth: `Authorization: Bearer <token>` or `?token=` (WS and `<img>`).
`GET /` and `GET /health` unauthenticated. Origin mismatch on `/ws` and
`POST /action` = 403 (also under `--allow-no-auth`).

| Route | Meaning |
|---|---|
| `GET /` | floating-window UI (chat/content/camera/voice/api panels, draggable, toggleable, zero external resources) |
| `GET /health` | liveness + client count |
| `GET /state` | authoritative state snapshot |
| `POST /action` | apply one action (same schema as WS), broadcasts to all ends |
| `GET /camera/frame` | latest frame; 403 if camera off, 503 if no provider |
| `GET /camera/stream` | MJPEG stream; same 403/503 rules, stops when toggled off |
| `WS /ws?token=` | snapshot on connect, then action broadcasts with monotonic `seq` + `origin` |

Actions: `chat.send {role,text}`, `content.set {title,body}`,
`panel.toggle {panel,on}`, `voice.state {state,level}`,
`camera.toggle {on}`. Invalid actions are rejected to the sender only,
state unchanged. Limits: 1 MiB WS frame (close 1009), 64 connections,
read/idle/send timeouts — see modules/console/README.md.

UI (2026-12-22 round 2): avatar area is a camera mini display
(click toggles the camera; live MJPEG when on, avatar fallback when
off), a one-line scrolling ticker above it shows content title/body
(or the latest assistant reply), and the content panel lives inside
the menu drawer (bottom-nav 内容 opens the drawer).

AI reply (AMD): with `AMD_RADEON_API_KEY` (or `_2`) in the server
environment, `chat.send {role:"user"}` is answered by the AMD Radeon
API (`AMD_RADEON_BASE_URL`, model `VISIONCORE_AMD_MODEL`, default
Qwen4-35B-A3B, thinking off) and broadcast as an assistant message;
`VISIONCORE_AI_REPLY=0` disables. If the camera is on and the user
asks to look （看/画面/摄像头/识别/理解/直播/屏幕）, the current frame
is attached for vision understanding. Failures surface as a system
message. `GET /health` reports `ai_provider` / `ai_model`. The key
never reaches clients or state.

Voice in the browser uses Web Speech API when present; the UI states
plainly that Chrome-class browsers send mic audio to the vendor cloud.
Absent API = button disabled, no fake recognition.

## mic (capture / VAD / transcription)

Python contract (modules/mic/README.md): `MicModule(backend, transcriber,
on_segment, save=False)`, `start()/stop()/health()/get_event()`.
Backends: `MockBackend`, `ArecordBackend` (16 kHz mono s16le),
`PwRecordBackend`. `EnergyVAD` cuts a segment after >1 s pause
(Zhang spec), 30 s max segment (truncated flag). Transcribers:
`MockTranscriber`, `WhisperCppTranscriber` (whisper-cli subprocess).
Default: no capture until `start()`, no audio saved to disk, missing
binary/device raises instead of faking; backend death moves state to
`error` with `health()["last_error"]`.

## camera (capture / frames / display)

Python contract (modules/camera/README.md): `CameraModule(backend)`,
`start()/stop()/latest_frame()/snapshot()/mjpeg_chunks()/health()`.
Backends: `MockCamera` (labelled synthetic PPM), `V4L2Backend`
(ffmpeg `/dev/video0` MJPEG pipe), optional `OpenCVBackend`.
Default off; missing device raises, never fake frames; backend death =
`error` state + `last_error`.

## Wiring camera+mic into console (integration point)

`console.server.make_server(frame_provider=cam.snapshot_bytes)`-style
injection feeds `/camera/frame|stream`; `camera.toggle` gates it.
Mic segments/transcripts are pushed as `chat.send`/`voice.state`
actions. This wiring is designed and unit-tested with injected fakes;
live wiring on ai is pending Zhang powering it on.
