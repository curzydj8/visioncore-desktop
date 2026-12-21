# VisionCore Mic (module)

Microphone capture + energy VAD segmentation + optional transcription.
Astra core (`mic.py`, gpt-6.3-astra), till integration fixes + tests.
Pure standard library. **Not yet verified on real hardware** (ai machine
off; no arecord/pw-record/whisper-cli in the dev VM — subprocess plumbing
is verified with fake binaries, see Tests).

## Privacy / honest failure

- Constructing `MicModule` captures nothing. Capture starts only on
  `start()`. Audio is **not saved to disk by default** (`save=False`);
  `save=True` + `save_dir` writes `segment-<n>.wav` per segment.
- No content detection: the module only segments and (if a transcriber is
  configured) transcribes after the user started it.
- Missing binary/model/device raises `BackendUnavailableError` /
  `TranscriberUnavailableError` — never fake audio, never fake transcript.
  A transcriber failure mid-stream is recorded on the event
  (`transcript=None`, `error="..."`), the pipeline keeps running.
- No fake success: subprocess backends pipe stderr (never DEVNULL) into a
  bounded tail and probe at startup (`startup_probe_s=0.25`); a backend
  that dies immediately (bad device / no permission) makes `start()` raise
  `BackendUnavailableError` with the stderr tail, state stays `stopped`.
  A backend that dies later moves state to `error`; `health()["last_error"]`
  always exposes the reason and an `{"type": "error"}` event is queued.

## Segmentation spec (Zhang)

Pause **> 1 s** ends a segment (`EnergyVAD(hangover_s=1.0)` default).
Pauses shorter than the hangover stay inside one segment (inner silence
kept in PCM). Trailing silence is excluded: `len(pcm)` always matches
`end_s - start_s` at 16 kHz s16le mono. Segments shorter than
`min_segment_s` (default 0.1) are dropped as clicks. Continuous
speech/noise is cut at `max_segment_s` (default 30 s): the cut segment has
`AudioSegment.truncated=True` and its event carries `"truncated": True`, so
segment PCM memory is bounded.

## Contract

```python
from mic import MicModule, MockBackend, MockTranscriber

mic = MicModule()                       # real: ArecordBackend, save=False
mic = MicModule(backend=MockBackend(script=[("speech", 0.5),
                                            ("silence", 1.2)]),
                transcriber=MockTranscriber("hello"),
                on_segment=lambda seg, text: print(seg.start_s, text))
mic.start()                             # threaded capture (daemon)
event = mic.get_event(timeout=5)        # {"type": "segment", "segment":
                                        #  AudioSegment, "transcript": ...,
                                        #  "error": None, "start_s", "end_s"}
mic.stop()                              # flushes pending segment
mic.health()  # {state, backend, available, reason, sample_rate,
              #  segments_emitted, save, transcriber, transcriber_available,
              #  last_error, events_dropped, event_queue_size,
              #  capture_thread_alive}
```

- State machine: `stopped` → `running` → `stopped` | `error` | `stopping`.
  `start()` while running, `stop()`/`pump()` while not running raise
  `InvalidStateError`. Backend start failure leaves state `stopped` with
  `last_error` set. EOF (threaded or via `pump`) auto-stops: clean EOF →
  `stopped`, dead backend / capture exception → `error`; `stop()` after
  auto-stop raises. Restart from `stopped`/`error` is allowed.
- `stop(join_timeout_s=2.0)`: if the capture thread is stuck (e.g. in a
  long transcription) state becomes `stopping` and `start()` is refused
  until that thread exits — never two capture threads at once.
- `events` is a bounded queue (`event_queue_size=128`): on overflow the
  oldest event is dropped and counted in `health()["events_dropped"]`.
- Saved files are `segment-<n>-<unique>.wav`; concurrent emits and a fresh
  module reusing `save_dir` never overwrite an earlier recording.
- `start(threaded=False)` + `pump(max_chunks=None)` drives capture
  synchronously (tests / headless loops). `pump` returns chunks read.
- `AudioSegment`: `start_s, end_s, pcm (bytes), sample_rate, channels,
  sample_width`, property `duration_s`. Times are stream-relative seconds.

## Backends (duck-typed protocol)

`name`, `sample_rate`, `available() -> (bool, reason)`, `start()`,
`stop()`, `read_chunk() -> bytes | None` (mono s16le PCM chunk, `None`=EOF).

- `MockBackend(script=[("speech"|"silence", seconds), ...], chunk_ms=20)`
  — deterministic sine/silence; `inject_pcm(bytes)` appends raw PCM.
- `ArecordBackend(device="default", sample_rate=16000, chunk_ms=20,
  arecord_path=None, startup_probe_s=0.25)` — `arecord -q -D <device>
  -f S16_LE -r 16000 -c 1 -t raw`. `available()` checks the binary only;
  reason says "device not probed", but `start()` probes the process and
  fails with the stderr tail if it dies immediately.
- `PwRecordBackend(device=None, ..., startup_probe_s=0.25)` —
  `pw-record --rate 16000 --channels 1 --format s16 -` (`--target` when
  device given). Same stderr/probe behaviour. Both expose `last_error`.

## Transcribers (duck-typed protocol)

`name`, `available() -> (bool, reason)`, `transcribe(segment) -> str`.

- `MockTranscriber(text)` — str, list (consumed in order, last repeats),
  or callable(segment) -> str.
- `WhisperCppTranscriber(model_path, binary="whisper-cli", language=None)`
  — writes segment to a temp WAV, runs `whisper-cli -m <model> -f <wav>
  -nt [-l <lang>]`, returns stripped stdout, **always deletes the temp
  WAV**. Missing binary/model raises; non-zero exit raises `MicError`.

## Tests

```bash
cd modules/mic && python3 -m unittest test_mic -v   # 34 tests
```

Covers VAD cut points (incl. exact 1.0 s boundary, inner pause, flush,
click drop), mock full flow (callback/events/transcript/health),
threaded flow, illegal transitions + restart, missing arecord/pw-record/
whisper errors, privacy save on/off, transcriber/callback failure
isolation, fake-binary subprocess round-trips for arecord and
whisper-cli (incl. temp-WAV cleanup), and 2026-12-22 P1 regressions:
startup/late backend death with stderr tail, thread-exception state,
bounded events queue, VAD max-segment truncation, stop-orphan restart
refusal, unique save filenames.

## Not yet verified (needs ai machine)

- Real `arecord` device capture (levels, device names, chunk timing).
- `pw-record` command-line flags against a real PipeWire session.
- Real `whisper-cli` + model transcription quality/latency.
- VAD threshold (RMS 500) against real room noise / real speech.
