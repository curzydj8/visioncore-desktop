"""VisionCore camera module.

Provides a privacy default-off camera interface for a local console, including
single-frame snapshots and MJPEG streaming.

The state machine starts in "stopped" and changes to "running" only after the
selected backend starts successfully; a subprocess backend that dies during
the startup probe makes start() raise with its stderr tail. EOF moves the
module to "stopped" (clean) or "error" (backend died; health()["last_error"]
says why), never leaving a dead backend reported as capturing. Constructing
a module captures nothing.
The backend contract is duck typed: a backend has name, format, width, and
height attributes, an available() method returning (bool, reason), start(),
stop(), and read_frame() returning (data, format, width, height) or None.

Use mjpeg_chunks() to produce multipart frames for a console stream. Failures
are reported honestly when ffmpeg, a camera device, or OpenCV is unavailable.
The mock backend produces clearly labelled synthetic PPM frames.

This module has not yet been verified on real camera hardware. The AI machine
is off and no /dev/video0 device is available here.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Iterator


VERSION = "0.1.0"
STDERR_TAIL_BYTES = 8192
DEFAULT_MAX_BUFFER_BYTES = 8 * 1024 * 1024

CONTENT_TYPES = {
    "jpeg": "image/jpeg",
    "ppm": "image/x-portable-pixmap",
    "png": "image/png",
}


class CameraError(Exception):
    """Base exception for camera module failures."""


class BackendUnavailableError(CameraError):
    """Raised when a camera backend cannot be started or used."""


class InvalidStateError(CameraError):
    """Raised when an operation is invalid for the current camera state."""


@dataclass
class Frame:
    """A captured camera frame."""

    data: bytes
    format: str
    width: int
    height: int
    timestamp: float
    seq: int

    def __iter__(self):
        yield self.data
        yield self.format
        yield self.width
        yield self.height
        yield self.timestamp
        yield self.seq


def make_ppm(width: int, height: int, seq: int) -> bytes:
    """Build a deterministic synthetic binary PPM image for the given sequence."""
    if width < 0 or height < 0:
        raise ValueError("width and height must be non-negative")

    header = f"P6\n{width} {height}\n255\n".encode("ascii")
    pixels = bytearray(width * height * 3)

    rectangle_width = max(1, width // 5) if width else 0
    rectangle_height = max(1, height // 4) if height else 0
    travel = max(1, width - rectangle_width + 1) if width else 1
    rectangle_x = (seq * 3) % travel
    rectangle_y = (seq * 2) % max(1, height - rectangle_height + 1)

    offset = 0
    for y in range(height):
        for x in range(width):
            red = (x * 255 // max(1, width - 1)) if width > 1 else 0
            green = (y * 255 // max(1, height - 1)) if height > 1 else 0
            blue = (x + y + seq * 7) % 256

            if (
                rectangle_x <= x < rectangle_x + rectangle_width
                and rectangle_y <= y < rectangle_y + rectangle_height
            ):
                red, green, blue = 255, 255, 255

            pixels[offset : offset + 3] = bytes((red, green, blue))
            offset += 3

    return header + bytes(pixels)


def extract_jpegs(buffer: bytes) -> tuple[list[bytes], bytes]:
    """Extract complete JPEG images and return the unconsumed partial tail."""
    images: list[bytes] = []
    position = 0
    length = len(buffer)

    while True:
        soi = buffer.find(b"\xff\xd8", position)
        if soi < 0:
            trailing = b"\xff" if buffer.endswith(b"\xff") else b""
            return images, trailing

        eoi = buffer.find(b"\xff\xd9", soi + 2)
        if eoi < 0:
            return images, buffer[soi:]

        images.append(buffer[soi : eoi + 2])
        position = eoi + 2
        if position >= length:
            return images, b""


def mjpeg_chunk(frame: Frame, boundary: str = "frame") -> bytes:
    """Build one multipart MJPEG chunk from a frame."""
    boundary_bytes = boundary.encode("ascii")
    content_type = CONTENT_TYPES.get(frame.format.lower(), "application/octet-stream")
    return (
        b"--"
        + boundary_bytes
        + b"\r\nContent-Type: "
        + content_type.encode("ascii")
        + b"\r\nContent-Length: "
        + str(len(frame.data)).encode("ascii")
        + b"\r\n\r\n"
        + frame.data
        + b"\r\n"
    )


class MockCamera:
    """Synthetic camera backend producing deterministic PPM frames.

    The fps argument is nominal metadata only. read_frame() never sleeps;
    callers are responsible for pacing.
    """

    name = "mock"
    format = "ppm"

    def __init__(
        self,
        width: int = 64,
        height: int = 48,
        fps: float = 10.0,
        max_frames: int | None = None,
    ):
        if width <= 0 or height <= 0:
            raise ValueError("width and height must be positive")
        if max_frames is not None and max_frames < 0:
            raise ValueError("max_frames must be non-negative or None")
        self.width = width
        self.height = height
        self.fps = fps
        self.max_frames = max_frames
        self._started = False
        self._counter = 0
        self.last_error = None

    def available(self) -> tuple[bool, str]:
        return True, "mock camera (synthetic frames)"

    def start(self) -> None:
        self._counter = 0
        self._started = True
        self.last_error = None

    def stop(self) -> None:
        self._started = False

    def read_frame(self) -> tuple[bytes, str, int, int] | None:
        if not self._started:
            return None
        if self.max_frames is not None and self._counter >= self.max_frames:
            return None
        data = make_ppm(self.width, self.height, self._counter)
        self._counter += 1
        return data, "ppm", self.width, self.height



class V4L2Backend:
    """Linux V4L2 backend using ffmpeg and an MJPEG image pipe.

    stderr is piped (never DEVNULL) and drained into a bounded tail; a
    process that dies during the startup probe fails start() with that
    tail in the error, and a later death is recorded in last_error.
    The partial-JPEG buffer is capped: a stream with SOI but no EOI
    cannot grow memory without bound.
    """

    name = "v4l2-ffmpeg"
    format = "jpeg"

    def __init__(
        self,
        device: str = "/dev/video0",
        width: int = 640,
        height: int = 480,
        fps: int = 15,
        ffmpeg_path: str | None = None,
        startup_probe_s: float = 0.25,
        max_buffer_bytes: int = DEFAULT_MAX_BUFFER_BYTES,
    ):
        if int(max_buffer_bytes) <= 0:
            raise ValueError("max_buffer_bytes must be positive")
        self.device = device
        self.width = width
        self.height = height
        self.fps = fps
        self.ffmpeg_path = ffmpeg_path
        self.startup_probe_s = float(startup_probe_s)
        self.max_buffer_bytes = int(max_buffer_bytes)
        self._process: subprocess.Popen[bytes] | None = None
        self._buffer = b""
        self._pending: list[bytes] = []
        self.last_error: str | None = None
        self._stderr_tail = bytearray()
        self._stderr_thread: threading.Thread | None = None
        self._lock = threading.RLock()

    def available(self) -> tuple[bool, str]:
        executable = shutil.which(self.ffmpeg_path or "ffmpeg")
        device_exists = os.path.exists(self.device)

        if not executable and not device_exists:
            return (
                False,
                f"ffmpeg not found and camera device does not exist: {self.device}",
            )
        if not executable:
            return False, "ffmpeg not found"
        if not device_exists:
            return False, f"camera device does not exist: {self.device}"
        return True, f"ffmpeg and camera device available: {self.device}"

    def _drain_stderr(self, stream) -> None:
        try:
            while True:
                data = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
                if not data:
                    return
                self._stderr_tail.extend(data)
                if len(self._stderr_tail) > STDERR_TAIL_BYTES:
                    del self._stderr_tail[: len(self._stderr_tail) - STDERR_TAIL_BYTES]
        except (OSError, ValueError):
            return

    def _exit_error(self, process) -> str:
        thread = self._stderr_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        tail = bytes(self._stderr_tail).decode("utf-8", "replace").strip()
        message = f"ffmpeg exited with status {process.returncode}"
        return f"{message}: {tail}" if tail else message

    @staticmethod
    def _close_pipes(process) -> None:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def start(self) -> None:
        available, reason = self.available()
        if not available:
            self.last_error = reason
            raise BackendUnavailableError(reason)

        command = [
            shutil.which(self.ffmpeg_path or "ffmpeg") or "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "v4l2",
            "-video_size",
            f"{self.width}x{self.height}",
            "-framerate",
            str(self.fps),
            "-i",
            self.device,
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-",
        ]
        with self._lock:
            if self._process is not None:
                self.stop()  # never leak the previous ffmpeg / camera
            self.last_error = None
            self._stderr_tail = bytearray()
            self._buffer = b""
            self._pending = []
            try:
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except OSError as exc:
                self.last_error = f"could not start ffmpeg: {exc}"
                raise BackendUnavailableError(self.last_error) from exc
            self._process = process
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr,
                args=(process.stderr,),
                name="visioncore-camera-stderr",
                daemon=True,
            )
            self._stderr_thread.start()
            deadline = time.monotonic() + max(0.0, self.startup_probe_s)
            while True:
                if process.poll() is not None:
                    self.last_error = self._exit_error(process)
                    self._process = None
                    self._close_pipes(process)
                    raise BackendUnavailableError(self.last_error)
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.01)

    def read_frame(self) -> tuple[bytes, str, int, int] | None:
        while True:
            with self._lock:
                process = self._process
                if process is None or process.stdout is None:
                    return None
                if self._pending:
                    return self._pending.pop(0), "jpeg", self.width, self.height
                images, self._buffer = extract_jpegs(self._buffer)
                if images:
                    self._pending.extend(images)
                    continue
                if len(self._buffer) > self.max_buffer_bytes:
                    size = len(self._buffer)
                    self._buffer = b""
                    self.last_error = (
                        f"partial JPEG exceeded max_buffer_bytes "
                        f"({size} > {self.max_buffer_bytes}); buffer dropped"
                    )
                    raise CameraError(self.last_error)
            # read1 outside the lock: stop() must be able to terminate the
            # process (which unblocks this read) without waiting on us.
            try:
                chunk = process.stdout.read1(65536)
            except (OSError, ValueError):
                chunk = b""
            with self._lock:
                if self._process is not process:
                    return None  # stopped/restarted while reading
                if not chunk:
                    images, self._buffer = extract_jpegs(self._buffer)
                    self._pending.extend(images)
                    if self._pending:
                        return self._pending.pop(0), "jpeg", self.width, self.height
                    if process.poll() is not None:
                        self.last_error = self._exit_error(process)
                    return None
                self._buffer += chunk

    def stop(self) -> None:
        with self._lock:
            process = self._process
            self._process = None
            self._buffer = b""
            self._pending = []
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        else:
            process.wait()
        self._close_pipes(process)


class OpenCVBackend:
    """Optional OpenCV camera backend with lazy cv2 imports."""

    name = "opencv"
    format = "jpeg"

    def __init__(self, index: int = 0, width: int = 640, height: int = 480):
        self.index = index
        self.width = width
        self.height = height
        self._cv2: Any = None
        self._capture: Any = None
        self.last_error: str | None = None
        self._lock = threading.RLock()

    def _import_cv2(self) -> Any:
        if self._cv2 is None:
            try:
                import cv2
            except ImportError:
                return None
            self._cv2 = cv2
        return self._cv2

    def available(self) -> tuple[bool, str]:
        if self._import_cv2() is None:
            return False, "opencv (cv2) not installed"
        return True, "opencv (cv2) installed"

    def start(self) -> None:
        cv2 = self._import_cv2()
        if cv2 is None:
            self.last_error = "opencv (cv2) not installed"
            raise BackendUnavailableError(self.last_error)
        self.stop()  # release any previous capture; never leak the camera
        self.last_error = None

        try:
            capture = cv2.VideoCapture(self.index)
            capture.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            capture.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            opened = bool(capture.isOpened())
        except Exception as exc:
            self.last_error = f"could not open OpenCV camera: {exc}"
            raise BackendUnavailableError(self.last_error) from exc

        if not opened:
            try:
                capture.release()
            except Exception:
                pass
            self.last_error = f"could not open OpenCV camera index {self.index}"
            raise BackendUnavailableError(self.last_error)

        self._capture = capture

    def read_frame(self) -> tuple[bytes, str, int, int] | None:
        with self._lock:
            if self._capture is None or self._cv2 is None:
                return None
            ok, frame = self._capture.read()
            if not ok:
                self.last_error = "OpenCV capture read failed (camera lost?)"
                return None
            ok, encoded = self._cv2.imencode(".jpg", frame)
            if not ok:
                self.last_error = "OpenCV could not encode a JPEG frame"
                raise CameraError(self.last_error)
            actual_height, actual_width = frame.shape[:2]
            return encoded.tobytes(), "jpeg", int(actual_width), int(actual_height)

    def stop(self) -> None:
        with self._lock:
            if self._capture is not None:
                self._capture.release()
                self._capture = None


class CameraModule:
    """Camera lifecycle manager with optional background capture."""

    def __init__(
        self,
        backend: Any = None,
        clock: Callable[[], float] | None = None,
    ):
        self.backend = backend if backend is not None else V4L2Backend()
        self.clock = clock if clock is not None else time.monotonic
        self.state = "stopped"
        self._latest: Frame | None = None
        self._frames_captured = 0
        self._seq = 0
        self._timestamps: deque[float] = deque(maxlen=120)
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self.last_error: str | None = None

    def start(self, threaded: bool = True) -> None:
        with self._lock:
            if self.state == "running":
                raise InvalidStateError("camera is already running")
            if self._thread is not None and self._thread.is_alive():
                raise InvalidStateError(
                    "previous capture thread is still stopping; "
                    "retry start() after it exits"
                )
            self._thread = None
            self.last_error = None
            try:
                self.backend.start()
            except Exception as exc:
                self.last_error = str(exc) or exc.__class__.__name__
                self.state = "stopped"
                raise
            self.state = "running"
            self._seq = 0
            self._frames_captured = 0
            self._timestamps.clear()
            self._latest = None
            self._stop_event.clear()

            if threaded:
                self._thread = threading.Thread(
                    target=self._capture_loop,
                    name="visioncore-camera",
                    daemon=True,
                )
                self._thread.start()
            else:
                self._thread = None

    def _backend_error(self) -> str | None:
        error = getattr(self.backend, "last_error", None)
        return str(error) if error else None

    def _finish_capture(self, error: str | None = None) -> None:
        """Transition out of running after EOF/error; clean up backend."""
        try:
            self.backend.stop()
        except Exception:
            pass
        with self._lock:
            if error:
                self.last_error = error
            self.state = "error" if (error or self.last_error) else "stopped"
            if self._thread is threading.current_thread():
                self._thread = None

    def _capture_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                captured = self.pump(1)
                if captured == 0:
                    break
        except Exception as exc:
            if self._stop_event.is_set():
                return  # stop() owns the transition
            self.last_error = str(exc) or exc.__class__.__name__
            self._finish_capture(self.last_error)
        else:
            # pump() already transitioned on EOF; nothing more to do.
            with self._lock:
                if self._thread is threading.current_thread() and self.state != "running":
                    self._thread = None

    def pump(self, max_frames: int = 1) -> int:
        with self._lock:
            if self.state != "running":
                raise InvalidStateError("camera is not running")

        if max_frames <= 0:
            return 0

        captured = 0
        for _ in range(max_frames):
            try:
                result = self.backend.read_frame()
            except Exception as exc:
                if not self._stop_event.is_set():
                    self.last_error = str(exc) or exc.__class__.__name__
                    self._finish_capture(self.last_error)
                raise
            if result is None:
                if not self._stop_event.is_set():
                    # EOF: clean end -> stopped; dead backend -> error.
                    self._finish_capture(self._backend_error())
                break

            data, image_format, width, height = result
            timestamp = self.clock()
            with self._lock:
                if self.state != "running" or self._stop_event.is_set():
                    break  # stop() raced us: do not record a post-stop frame
                self._seq += 1
                self._frames_captured += 1
                frame = Frame(
                    bytes(data),
                    str(image_format),
                    int(width),
                    int(height),
                    float(timestamp),
                    self._seq,
                )
                self._latest = frame
                self._timestamps.append(frame.timestamp)
            captured += 1

        return captured

    def stop(self) -> None:
        with self._lock:
            if self.state != "running":
                raise InvalidStateError("camera is not running")
            self._stop_event.set()
            thread = self._thread

        try:
            self.backend.stop()
        finally:
            orphan = False
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2.0)
                orphan = thread.is_alive()
            with self._lock:
                if orphan:
                    self.state = "stopping"
                    self.last_error = (
                        "capture thread did not exit within 2.0s of stop(); "
                        "start() is refused until it exits"
                    )
                else:
                    self.state = "stopped"
                    self._thread = None

    def latest_frame(self) -> Frame | None:
        with self._lock:
            return self._latest

    def snapshot(self, path: str) -> str:
        with self._lock:
            frame = self._latest
        if frame is None:
            raise CameraError("no frame has been captured")
        with open(path, "wb") as output:
            output.write(frame.data)
        return str(path)

    def snapshot_bytes(self) -> bytes | None:
        with self._lock:
            return None if self._latest is None else self._latest.data

    @property
    def frames_captured(self) -> int:
        with self._lock:
            return self._frames_captured

    def measured_fps(self) -> float:
        with self._lock:
            timestamps = tuple(self._timestamps)
        if len(timestamps) < 2:
            return 0.0
        span = timestamps[-1] - timestamps[0]
        if span <= 0:
            return 0.0
        return (len(timestamps) - 1) / span

    def health(self) -> dict[str, Any]:
        available, reason = self.backend.available()
        with self._lock:
            latest = self._latest
            state = self.state
            frames = self._frames_captured
            last_error = self.last_error or self._backend_error()

        return {
            "state": state,
            "backend": self.backend.name,
            "available": bool(available),
            "reason": reason,
            "format": self.backend.format,
            "width": self.backend.width,
            "height": self.backend.height,
            "frames_captured": frames,
            "fps": self.measured_fps(),
            "latest_seq": None if latest is None else latest.seq,
            "capturing": state == "running",
            "last_error": last_error,
        }

    def mjpeg_chunks(
        self,
        boundary: str = "frame",
        max_frames: int | None = None,
    ) -> Iterator[bytes]:
        with self._lock:
            if self.state != "running":
                raise InvalidStateError("camera is not running")

        def generate() -> Iterator[bytes]:
            count = 0
            while max_frames is None or count < max_frames:
                try:
                    if self.pump(1) == 0:
                        return
                except Exception:
                    # Backend failure already recorded in last_error/state;
                    # end the stream cleanly instead of raising mid-HTTP.
                    return
                frame = self.latest_frame()
                if frame is None:
                    return
                yield mjpeg_chunk(frame, boundary)
                count += 1

        return generate()
