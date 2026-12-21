"""VisionCore microphone capture and speech segmentation.

Privacy defaults: constructing a MicModule captures nothing, and audio is not
written to disk unless save=True and save_dir is supplied. Capture begins only
after start().

MicModule states are "stopped", "running", "stopping" (stop() timed out
waiting for the capture thread; start() is refused until that thread exits)
and "error" (backend died / capture raised; see health()["last_error"]).
EOF ends capture: state becomes "stopped" for a clean EOF and "error" when
the backend exited unexpectedly. A subprocess backend that dies during the
startup probe makes start() raise BackendUnavailableError with the stderr
tail, so state never reports "running" for a dead backend.
With threaded=False, the caller drives capture through pump(); pump()
hitting EOF likewise transitions out of "running".

Backends expose name and sample_rate, available() -> (ok, reason),
start(), stop(), and read_chunk() -> bytes | None. Chunks contain mono
s16le PCM; None indicates EOF. Transcribers expose name, available(), and
transcribe(segment). Missing or unusable backends and transcribers report
errors; transcription is never fabricated.

Real hardware has not yet been verified (AI machine off).
"""

from __future__ import annotations

import math
import os
import queue
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from dataclasses import dataclass
from typing import Callable, Optional, Union

VERSION = "0.1.0"
SAMPLE_RATE = 16000
STDERR_TAIL_BYTES = 8192
DEFAULT_EVENT_QUEUE_SIZE = 128
DEFAULT_MAX_SEGMENT_S = 30.0


class MicError(Exception):
    """Base exception for microphone module errors."""


class BackendUnavailableError(MicError):
    """Raised when a capture backend cannot be used."""


class TranscriberUnavailableError(MicError):
    """Raised when a transcription backend cannot be used."""


class InvalidStateError(MicError):
    """Raised when an operation is invalid for the current module state."""


@dataclass
class AudioSegment:
    start_s: float
    end_s: float
    pcm: bytes
    sample_rate: int = SAMPLE_RATE
    channels: int = 1
    sample_width: int = 2
    truncated: bool = False  # True when cut at EnergyVAD.max_segment_s

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s


class MockBackend:
    """Deterministic PCM source for tests and development."""

    name = "mock"

    def __init__(
        self,
        script=None,
        sample_rate: int = SAMPLE_RATE,
        chunk_ms: int = 20,
        amplitude: int = 8000,
        frequency: float = 440.0,
    ):
        self.sample_rate = int(sample_rate)
        self.chunk_ms = int(chunk_ms)
        self.amplitude = int(amplitude)
        self.frequency = float(frequency)
        self.script = list(script) if script is not None else [
            ("speech", 0.4),
            ("silence", 1.2),
            ("speech", 0.4),
        ]
        self._validate_script()
        self._script_index = 0
        self._script_offset = 0
        self._phase = 0
        self._injected = bytearray()
        self._injected_offset = 0
        self._started = False
        self._stopped = True
        self.last_error = None
        self._lock = threading.Lock()

    def _validate_script(self) -> None:
        for kind, duration_s in self.script:
            if kind not in ("speech", "silence"):
                raise ValueError("script kind must be 'speech' or 'silence'")
            if float(duration_s) < 0:
                raise ValueError("script durations must be non-negative")

    def available(self) -> tuple[bool, str]:
        return True, "mock backend"

    def start(self) -> None:
        with self._lock:
            self._script_index = 0
            self._script_offset = 0
            self._phase = 0
            self._injected_offset = 0
            self._started = True
            self._stopped = False

    def inject_pcm(self, pcm: bytes) -> None:
        with self._lock:
            self._injected.extend(bytes(pcm))

    def read_chunk(self) -> Optional[bytes]:
        with self._lock:
            if not self._started or self._stopped:
                return None

            chunk_samples = max(1, self.sample_rate * self.chunk_ms // 1000)
            chunk_bytes = chunk_samples * 2

            while self._script_index < len(self.script):
                kind, duration_s = self.script[self._script_index]
                total_samples = int(round(float(duration_s) * self.sample_rate))
                remaining = total_samples - self._script_offset
                if remaining <= 0:
                    self._script_index += 1
                    self._script_offset = 0
                    continue

                count = min(chunk_samples, remaining)
                self._script_offset += count
                if kind == "silence":
                    return b"\x00\x00" * count

                values = []
                for _ in range(count):
                    value = int(self.amplitude * math.sin(
                        2.0 * math.pi * self.frequency * self._phase / self.sample_rate
                    ))
                    values.append(max(-32768, min(32767, value)))
                    self._phase += 1
                return struct.pack("<" + "h" * count, *values)

            if self._injected_offset < len(self._injected):
                end = min(self._injected_offset + chunk_bytes, len(self._injected))
                result = bytes(self._injected[self._injected_offset:end])
                self._injected_offset = end
                return result
            return None

    def stop(self) -> None:
        with self._lock:
            self._stopped = True



class _SubprocessBackend:
    """Shared subprocess plumbing: stderr tail capture + startup probe.

    stderr is piped (never DEVNULL) and drained by a daemon thread into a
    bounded tail buffer, so a backend that dies on a bad device / missing
    permission surfaces its own error text via last_error instead of
    silently producing zero audio.
    """

    name = "subprocess"

    def _init_subprocess(self, startup_probe_s: float) -> None:
        self.startup_probe_s = float(startup_probe_s)
        self._process = None
        self._lock = threading.RLock()  # start() calls stop() under the lock
        self.last_error = None
        self._stderr_tail = bytearray()
        self._stderr_thread = None

    @property
    def chunk_bytes(self) -> int:
        return max(1, self.sample_rate * self.chunk_ms // 1000) * 2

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

    def _stderr_text(self) -> str:
        return bytes(self._stderr_tail).decode("utf-8", "replace").strip()

    def _exit_error(self, process) -> str:
        # Give the stderr drainer a brief chance to deliver the tail.
        thread = self._stderr_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        tail = self._stderr_text()
        message = f"{self.name} exited with status {process.returncode}"
        return f"{message}: {tail}" if tail else message

    def _spawn(self, command) -> None:
        with self._lock:
            if self._process is not None:
                self.stop()
            self.last_error = None
            self._stderr_tail = bytearray()
            try:
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except OSError as exc:
                self.last_error = f"could not start {self.name}: {exc}"
                raise BackendUnavailableError(self.last_error) from exc
            self._process = process
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr,
                args=(process.stderr,),
                name=f"VisionCoreMicStderr-{self.name}",
                daemon=True,
            )
            self._stderr_thread.start()
            # Startup probe: a backend that dies immediately (bad device,
            # no permission) must fail start(), not report "running".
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

    @staticmethod
    def _close_pipes(process) -> None:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def read_chunk(self) -> Optional[bytes]:
        process = self._process
        if process is None or process.stdout is None:
            return None
        data = bytearray()
        try:
            while len(data) < self.chunk_bytes:
                part = process.stdout.read(self.chunk_bytes - len(data))
                if not part:
                    break
                data.extend(part)
        except (OSError, ValueError):
            part = b""
        if data:
            return bytes(data)
        # EOF: distinguish a dead backend from a clean end of stream.
        if process.poll() is not None and self._process is process:
            self.last_error = self._exit_error(process)
        return None

    def stop(self) -> None:
        with self._lock:
            process = self._process
            self._process = None
        if process is None:
            return
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=1.0)
                except (subprocess.TimeoutExpired, OSError):
                    pass
        self._close_pipes(process)


class ArecordBackend(_SubprocessBackend):
    """Capture mono s16le PCM from arecord."""

    name = "arecord"

    def __init__(
        self,
        device: str = "default",
        sample_rate: int = SAMPLE_RATE,
        chunk_ms: int = 20,
        arecord_path: Optional[str] = None,
        startup_probe_s: float = 0.25,
    ):
        self.device = device
        self.sample_rate = int(sample_rate)
        self.chunk_ms = int(chunk_ms)
        self.arecord_path = arecord_path
        self._init_subprocess(startup_probe_s)

    def _binary(self) -> Optional[str]:
        candidate = self.arecord_path or "arecord"
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
        return shutil.which(candidate)

    def available(self) -> tuple[bool, str]:
        binary = self._binary()
        if binary is None:
            return False, "arecord not found"
        return True, "arecord binary present (device not probed)"

    def start(self) -> None:
        binary = self._binary()
        if binary is None:
            self.last_error = "arecord not found"
            raise BackendUnavailableError(self.last_error)
        self._spawn([
            binary, "-q", "-D", self.device, "-f", "S16_LE",
            "-r", str(self.sample_rate), "-c", "1", "-t", "raw",
        ])


class PwRecordBackend(_SubprocessBackend):
    """Capture mono s16le PCM from pw-record."""

    name = "pw-record"

    def __init__(
        self,
        device: Optional[str] = None,
        sample_rate: int = SAMPLE_RATE,
        chunk_ms: int = 20,
        pw_record_path: Optional[str] = None,
        startup_probe_s: float = 0.25,
    ):
        self.device = device
        self.sample_rate = int(sample_rate)
        self.chunk_ms = int(chunk_ms)
        self.pw_record_path = pw_record_path
        self._init_subprocess(startup_probe_s)

    def _binary(self) -> Optional[str]:
        candidate = self.pw_record_path or "pw-record"
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
        return shutil.which(candidate)

    def available(self) -> tuple[bool, str]:
        if self._binary() is None:
            return False, "pw-record not found"
        return True, "pw-record binary present (device not probed)"

    def start(self) -> None:
        binary = self._binary()
        if binary is None:
            self.last_error = "pw-record not found"
            raise BackendUnavailableError(self.last_error)
        command = [
            binary, "--rate", str(self.sample_rate), "--channels", "1",
            "--format", "s16", "-",
        ]
        if self.device is not None:
            command[1:1] = ["--target", self.device]
        self._spawn(command)


class EnergyVAD:
    """Segment speech using chunk RMS and a trailing-silence hangover."""

    def __init__(
        self,
        threshold_rms: float = 500.0,
        hangover_s: float = 1.0,
        sample_rate: int = SAMPLE_RATE,
        min_segment_s: float = 0.1,
        max_segment_s: float = DEFAULT_MAX_SEGMENT_S,
    ):
        if float(max_segment_s) <= 0:
            raise ValueError("max_segment_s must be positive")
        self.threshold_rms = float(threshold_rms)
        self.hangover_s = float(hangover_s)
        self.sample_rate = int(sample_rate)
        self.min_segment_s = float(min_segment_s)
        # Hard cap on buffered segment PCM: continuous speech/noise is cut
        # into truncated segments instead of growing memory without bound.
        self.max_segment_s = float(max_segment_s)
        self.reset()

    def reset(self) -> None:
        self._time_s = 0.0
        self._active_start = None
        self._last_speech_end = None
        self._silence_s = 0.0
        self._pcm = bytearray()
        # Trailing silence is buffered separately: it joins the segment PCM
        # only if speech resumes (inner pause); if the hangover expires it
        # is excluded, so len(pcm) always matches end_s - start_s.
        self._pending_silence = bytearray()

    @property
    def _max_pcm_bytes(self) -> int:
        return max(2, int(self.max_segment_s * self.sample_rate) * 2)

    def _make_segment(self, pcm=None, end_s=None, truncated=False) -> Optional[AudioSegment]:
        if self._active_start is None or self._last_speech_end is None:
            return None
        segment = AudioSegment(
            start_s=self._active_start,
            end_s=self._last_speech_end if end_s is None else end_s,
            pcm=bytes(self._pcm) if pcm is None else bytes(pcm),
            sample_rate=self.sample_rate,
            truncated=truncated,
        )
        if segment.duration_s >= self.min_segment_s:
            return segment
        return None

    def _cut_at_cap(self, emitted: list) -> None:
        """Emit full-cap truncated segments while _pcm exceeds the cap."""
        cap = self._max_pcm_bytes
        while len(self._pcm) > cap and self._active_start is not None:
            cap_s = cap / 2 / self.sample_rate
            segment = self._make_segment(
                pcm=bytes(self._pcm[:cap]),
                end_s=self._active_start + cap_s,
                truncated=True,
            )
            if segment is not None:
                emitted.append(segment)
            del self._pcm[:cap]
            self._active_start += cap_s

    def feed(self, pcm: bytes) -> list[AudioSegment]:
        usable = bytes(pcm[:len(pcm) - (len(pcm) % 2)])
        if not usable:
            return []
        samples = struct.unpack("<" + "h" * (len(usable) // 2), usable)
        duration = len(samples) / self.sample_rate
        start = self._time_s
        end = start + duration
        self._time_s = end
        rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples))
        emitted = []

        if rms >= self.threshold_rms:
            if self._active_start is None:
                self._active_start = start
                self._pcm.clear()
            elif self._pending_silence:
                # Inner pause (< hangover): silence belongs to the segment.
                self._pcm.extend(self._pending_silence)
                self._pending_silence.clear()
            self._pcm.extend(usable)
            self._last_speech_end = end
            self._silence_s = 0.0
            self._cut_at_cap(emitted)
        elif self._active_start is not None:
            self._silence_s += duration
            if self._silence_s >= self.hangover_s:
                segment = self._make_segment()
                if segment is not None:
                    emitted.append(segment)
                self._active_start = None
                self._last_speech_end = None
                self._silence_s = 0.0
                self._pcm.clear()
                self._pending_silence.clear()
            else:
                self._pending_silence.extend(usable)
                if len(self._pending_silence) > self._max_pcm_bytes:
                    # Hangover longer than the cap: emit what we have rather
                    # than buffering silence without bound.
                    segment = self._make_segment()
                    if segment is not None:
                        emitted.append(segment)
                    self._active_start = None
                    self._last_speech_end = None
                    self._silence_s = 0.0
                    self._pcm.clear()
                    self._pending_silence.clear()

        return emitted

    def flush(self) -> list[AudioSegment]:
        segment = self._make_segment()
        self._active_start = None
        self._last_speech_end = None
        self._silence_s = 0.0
        self._pcm.clear()
        self._pending_silence.clear()
        return [segment] if segment is not None else []


class MockTranscriber:
    """Test transcriber; list text repeats its last item when exhausted."""

    name = "mock"

    def __init__(self, text: Union[str, list[str], Callable[[AudioSegment], str]] = "mock transcript"):
        self.text = text
        self._index = 0

    def available(self) -> tuple[bool, str]:
        return True, "mock transcriber"

    def transcribe(self, segment: AudioSegment) -> str:
        if callable(self.text):
            return self.text(segment)
        if isinstance(self.text, list):
            if not self.text:
                return ""
            value = self.text[min(self._index, len(self.text) - 1)]
            self._index += 1
            return value
        return self.text


class WhisperCppTranscriber:
    """Transcribe with whisper.cpp, using a temporary WAV that is always deleted."""

    name = "whisper-cpp"

    def __init__(
        self,
        model_path,
        binary: str = "whisper-cli",
        language: Optional[str] = None,
        timeout_s: float = 120,
    ):
        self.model_path = os.fspath(model_path)
        self.binary = binary
        self.language = language
        self.timeout_s = float(timeout_s)

    def _resolved_binary(self) -> Optional[str]:
        if os.path.isfile(self.binary) and os.access(self.binary, os.X_OK):
            return self.binary
        return shutil.which(self.binary)

    def available(self) -> tuple[bool, str]:
        binary = self._resolved_binary()
        if binary is None:
            return False, f"whisper.cpp binary not found: {self.binary}"
        if not os.path.isfile(self.model_path):
            return False, f"whisper.cpp model file not found: {self.model_path}"
        return True, "whisper.cpp available"

    def transcribe(self, segment: AudioSegment) -> str:
        ok, reason = self.available()
        if not ok:
            raise TranscriberUnavailableError(reason)

        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as temp:
                temp_path = temp.name
            with wave.open(temp_path, "wb") as wav_file:
                wav_file.setnchannels(1)
                wav_file.setsampwidth(2)
                wav_file.setframerate(segment.sample_rate)
                wav_file.writeframes(segment.pcm)

            command = [
                self._resolved_binary(), "-m", self.model_path,
                "-f", temp_path, "-nt",
            ]
            if self.language:
                command.extend(["-l", self.language])
            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise MicError(f"whisper.cpp failed to run: {exc}") from exc
            if result.returncode != 0:
                stderr_tail = (result.stderr or "")[-2000:].strip()
                raise MicError(
                    f"whisper.cpp exited with status {result.returncode}"
                    + (f": {stderr_tail}" if stderr_tail else "")
                )
            return (result.stdout or "").strip()
        finally:
            if temp_path is not None:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass


class MicModule:
    """Coordinate capture, VAD, optional transcription, and segment events."""

    def __init__(
        self,
        backend=None,
        vad=None,
        transcriber=None,
        on_segment=None,
        save: bool = False,
        save_dir=None,
        event_queue_size: int = DEFAULT_EVENT_QUEUE_SIZE,
    ):
        if int(event_queue_size) <= 0:
            raise ValueError("event_queue_size must be positive")
        self.backend = backend if backend is not None else ArecordBackend()
        self.vad = vad if vad is not None else EnergyVAD(
            sample_rate=self.backend.sample_rate
        )
        self.transcriber = transcriber
        self.on_segment = on_segment
        self.save = bool(save)
        self.save_dir = save_dir
        self.state = "stopped"
        # Bounded: a slow/absent consumer must not OOM the capture thread.
        # On overflow the oldest event is dropped and counted (health).
        self.events = queue.Queue(maxsize=int(event_queue_size))
        self.events_dropped = 0
        self.segments_emitted = 0
        self.last_callback_error = None
        self.last_error = None
        self._lock = threading.RLock()
        self._event_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self._generation = 0

    def _put_event(self, event) -> None:
        with self._event_lock:
            try:
                self.events.put_nowait(event)
                return
            except queue.Full:
                pass
            try:
                self.events.get_nowait()  # drop oldest, keep the newest
            except queue.Empty:
                pass
            self.events_dropped += 1
            try:
                self.events.put_nowait(event)
            except queue.Full:
                self.events_dropped += 1

    def start(self, threaded: bool = True) -> None:
        with self._lock:
            if self.state == "running":
                raise InvalidStateError("microphone module is already running")
            if self._thread is not None and self._thread.is_alive():
                # Orphan from a timed-out stop(): never run two capture
                # threads concurrently.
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
            self.vad.reset()
            self._stop_event.clear()
            self._generation += 1
            generation = self._generation
            self.state = "running"
            if threaded:
                self._thread = threading.Thread(
                    target=self._thread_loop,
                    args=(generation,),
                    name="VisionCoreMic",
                    daemon=True,
                )
                self._thread.start()
            else:
                self._thread = None

    def _emit(self, segments) -> None:
        for segment in segments:
            transcript = None
            error = None
            if self.transcriber is not None:
                try:
                    transcript = self.transcriber.transcribe(segment)
                except Exception as exc:
                    error = str(exc) or exc.__class__.__name__

            if self.save and self.save_dir:
                try:
                    os.makedirs(self.save_dir, exist_ok=True)
                    with self._lock:
                        self.segments_emitted += 1
                        index = self.segments_emitted
                    # Unique suffix: concurrent emits and a fresh module
                    # reusing save_dir must never overwrite an earlier file.
                    path = os.path.join(
                        self.save_dir,
                        f"segment-{index}-{uuid.uuid4().hex[:8]}.wav",
                    )
                    with wave.open(path, "wb") as wav_file:
                        wav_file.setnchannels(segment.channels)
                        wav_file.setsampwidth(segment.sample_width)
                        wav_file.setframerate(segment.sample_rate)
                        wav_file.writeframes(segment.pcm)
                except Exception as exc:
                    save_error = f"audio save failed: {exc}"
                    error = f"{error}; {save_error}" if error else save_error
            else:
                with self._lock:
                    self.segments_emitted += 1

            event = {
                "type": "segment",
                "segment": segment,
                "transcript": transcript,
                "error": error,
                "start_s": segment.start_s,
                "end_s": segment.end_s,
                "truncated": bool(getattr(segment, "truncated", False)),
            }
            self._put_event(event)
            if self.on_segment is not None:
                try:
                    self.on_segment(segment, transcript)
                except Exception as exc:
                    self.last_callback_error = str(exc) or exc.__class__.__name__

    def _backend_error(self):
        error = getattr(self.backend, "last_error", None)
        return str(error) if error else None

    def _finish_capture(self, error=None) -> None:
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

    def _read_once(self) -> bool:
        chunk = self.backend.read_chunk()
        if chunk is None:
            error = self._backend_error()
            self._emit(self.vad.flush())
            if error:
                self.last_error = error
                self._put_event({"type": "error", "error": error})
            if not self._stop_event.is_set():
                self._finish_capture(error)
            return False
        self._emit(self.vad.feed(chunk))
        return True

    def _thread_loop(self, generation: int) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    if not self._read_once():
                        return
                except Exception as exc:
                    # Honest failure: record + surface as an event, never
                    # silent, and never keep reporting "running".
                    if self._stop_event.is_set():
                        return
                    self.last_error = str(exc) or exc.__class__.__name__
                    self._put_event({"type": "error", "error": self.last_error})
                    try:
                        self._emit(self.vad.flush())
                    except Exception:
                        pass
                    self._finish_capture(self.last_error)
                    return
        finally:
            with self._lock:
                if generation == self._generation and self.state == "stopping":
                    # Orphan from a timed-out stop() finally exited.
                    self.state = "stopped"
                    self._thread = None

    def pump(self, max_chunks=None) -> int:
        with self._lock:
            if self.state != "running":
                raise InvalidStateError("microphone module is not running")
        count = 0
        while max_chunks is None or count < max_chunks:
            try:
                if not self._read_once():
                    break
            except Exception as exc:
                if not self._stop_event.is_set():
                    self.last_error = str(exc) or exc.__class__.__name__
                    self._put_event({"type": "error", "error": self.last_error})
                    self._finish_capture(self.last_error)
                raise
            count += 1
        return count

    def stop(self, join_timeout_s: float = 2.0) -> None:
        with self._lock:
            if self.state != "running":
                raise InvalidStateError("microphone module is not running")
            thread = self._thread
            self._stop_event.set()

        try:
            self.backend.stop()
        finally:
            orphan = False
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=join_timeout_s)
                orphan = thread.is_alive()
            self._emit(self.vad.flush())
            with self._lock:
                if orphan:
                    # Keep the thread reference: start() refuses until the
                    # orphan exits (its finally-block then sets "stopped").
                    self.state = "stopping"
                    self.last_error = (
                        "capture thread did not exit within "
                        f"{join_timeout_s}s of stop(); start() is refused "
                        "until it exits"
                    )
                else:
                    self._thread = None
                    self.state = "stopped"

    def health(self) -> dict:
        try:
            available, reason = self.backend.available()
        except Exception as exc:
            available, reason = False, str(exc) or exc.__class__.__name__
        transcriber_available = None
        if self.transcriber is not None:
            try:
                transcriber_available = bool(self.transcriber.available()[0])
            except Exception:
                transcriber_available = False
        with self._lock:
            state = self.state
            last_error = self.last_error or self._backend_error()
            thread_alive = bool(self._thread is not None and self._thread.is_alive())
        return {
            "state": state,
            "backend": self.backend.name,
            "available": bool(available),
            "reason": reason,
            "sample_rate": self.backend.sample_rate,
            "segments_emitted": self.segments_emitted,
            "save": self.save,
            "transcriber": self.transcriber.name if self.transcriber else None,
            "transcriber_available": transcriber_available,
            "last_error": last_error,
            "events_dropped": self.events_dropped,
            "event_queue_size": self.events.maxsize,
            "capture_thread_alive": thread_alive,
        }

    def get_event(self, timeout=None):
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty:
            return None
