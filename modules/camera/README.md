# VisionCore Camera (module)

Camera capture for the local console: latest frame, snapshot, MJPEG
stream chunks. Astra core (`camera.py`, gpt-6.3-astra), till integration
fixes + tests. Pure standard library (OpenCV optional, lazy import).
**Not yet verified on real hardware** (ai machine off, no `/dev/video0`
in the dev VM — ffmpeg pipe parsing is verified with a fake ffmpeg).

## Privacy / honest failure

- **Default off.** Constructing `CameraModule` captures nothing;
  `health()["capturing"]` is `False` until `start()` succeeds.
- Missing ffmpeg / device / OpenCV raises `BackendUnavailableError` with
  the specific reason — a real backend never returns fake frames. Mock
  frames are synthetic PPM and labelled `format="ppm"`, backend `"mock"`.
- No fake success: the V4L2 backend pipes ffmpeg stderr (never DEVNULL)
  into a bounded tail and probes at startup (`startup_probe_s=0.25`); an
  ffmpeg that dies immediately makes `start()` raise with the stderr tail
  and state stays `stopped`. A later death moves state to `error`;
  `health()["last_error"]` always exposes the reason.

## Contract

```python
from camera import CameraModule, MockCamera

cam = CameraModule()                    # real: V4L2Backend(/dev/video0)
cam = CameraModule(backend=MockCamera(width=64, height=48))
cam.start(threaded=False)               # or threaded=True (daemon loop)
cam.pump(1)                             # capture one frame (sync mode)
frame = cam.latest_frame()              # Frame or None before first frame
data, fmt, w, h, ts, seq = frame        # tuple contract; seq from 1, ++
cam.snapshot("/tmp/snap.ppm")           # write latest frame, returns path
cam.snapshot_bytes()                    # bytes or None
cam.measured_fps()                      # from frame timestamps, 0 if <2
cam.health()  # {state, backend, available, reason, format, width,
              #  height, frames_captured, fps, latest_seq, capturing,
              #  last_error}
for chunk in cam.mjpeg_chunks(max_frames=100):   # console MJPEG stream
    response.write(chunk)               # multipart/x-mixed-replace part
cam.stop()                              # latest frame remains available
```

- State machine: `stopped` → `running` → `stopped` | `error` | `stopping`.
  `start()` while running, `stop()`/`pump()`/`mjpeg_chunks()` while not
  running raise `InvalidStateError` (mjpeg raises immediately, not on
  first `next()`). Backend start failure leaves state `stopped` with
  `last_error` set. EOF (threaded or via `pump`) auto-stops: clean EOF →
  `stopped`, dead backend / capture exception → `error`, so health never
  claims capturing on a dead camera; `stop()` after auto-stop raises.
  Restart from `stopped`/`error` is allowed and clears `last_error`.
  A frame that arrives after `stop()` began is discarded, not recorded.
- `mjpeg_chunks(boundary="frame", max_frames=None)` captures **one new
  frame per chunk** (single-consumer; use `threaded=False`). Chunk format:
  `--<boundary>\r\nContent-Type: <type>\r\nContent-Length: <n>\r\n\r\n
  <bytes>\r\n`. Content types: jpeg→`image/jpeg`,
  ppm→`image/x-portable-pixmap`, png→`image/png`. Serve with
  `Content-Type: multipart/x-mixed-replace; boundary=frame`.
  For single-frame HTTP, serve `latest_frame().data` (pump first in sync
  mode, or run threaded and read latest).
- Restart resets `seq`/`frames_captured`. `clock` is injectable for
  deterministic fps tests.

## Backends (duck-typed protocol)

`name`, `format`, `width`, `height`, `available() -> (bool, reason)`,
`start()`, `stop()`, `read_frame() -> (data, format, w, h) | None`.

- `MockCamera(width=64, height=48, fps=10, max_frames=None)` —
  deterministic synthetic PPM (P6) gradient + moving rectangle;
  consecutive frames differ. `fps` is nominal; `read_frame` never sleeps.
- `V4L2Backend(device="/dev/video0", width=640, height=480, fps=15,
  ffmpeg_path=None, startup_probe_s=0.25, max_buffer_bytes=8MiB)` —
  `ffmpeg -f v4l2 -video_size WxH -framerate fps -i <device>
  -f image2pipe -vcodec mjpeg -`, JPEGs split from the pipe by
  `extract_jpegs()` (SOI/EOI scan; surplus frames queued, split SOI
  across reads handled). Pipe reads use `read1()` so small frames are
  not stalled waiting to fill a buffer. A partial JPEG (SOI, no EOI)
  exceeding `max_buffer_bytes` is dropped with a `CameraError` instead of
  growing memory without bound. Re-`start()` stops the previous ffmpeg;
  backends expose `last_error`.
- `OpenCVBackend(index=0, width=640, height=480)` — lazy `import cv2`;
  absent cv2 → `available()` False, `start()` raises. Not a dependency.

## Tests

```bash
cd modules/camera && python3 -m unittest test_camera -v   # 27 tests
```

Covers mock PPM generation/determinism/EOF, JPEG stream extraction
(garbage, partial tail, split SOI), module flow (seq increment,
snapshot, fps via fake clock, threaded EOF auto-stop), illegal
transitions, MJPEG chunk format/content-length/boundary/EOF, missing
ffmpeg/device/OpenCV errors, a fake-ffmpeg pipe test (two JPEGs in
one write both delivered, frames arrive while pipe stays open), and
2026-12-22 P1 regressions: startup/late ffmpeg death with stderr tail,
sync-pump death state, partial-JPEG buffer cap, stop-during-read race.

## Not yet verified (needs ai machine)

- Real V4L2 capture via ffmpeg (device modes, actual fps, frame sizes).
- OpenCV backend with cv2 installed and a real camera.
- Console HTTP wiring (single-frame + MJPEG endpoints) — module only
  provides the frame/chunk interfaces.
