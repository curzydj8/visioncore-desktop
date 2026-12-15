# Changelog

## 2.0.0 — 2026-12-16

Major release: VisionCore goes from a config-checking prototype to a resident
desktop perception service with a realtime voice pipeline.

### Resident service (8766, 15 FPS)
- `visioncore-app` is now a resident service: control worker, optional X11
  capture when DISPLAY is set (headless runs degraded instead of crashing),
  metrics/health sync every 2s, graceful shutdown on Ctrl-C/SIGTERM.
- Default port 8766, parallel to till-core on 8765 (untouched). Token via
  `VISIONCORE_TOKEN` environment variable (>=32 bytes), never in code or logs.
- Capture pacing uses deadline interval + skip-missed-ticks, so capture time
  no longer adds to the frame period. On-device measured: 300 frames / 20s =
  15.0 FPS (target 15), vs 2.722 FPS pre-upgrade (~5.5x).
- Bind policy: loopback + Tailscale CGNAT (100.64.0.0/10) only; LAN, public
  and 0.0.0.0 binds are rejected in config and API layers.
- `deploy/visioncore.service` systemd user unit; rollback is stop/disable.

### Realtime voice pipeline (`voice/`, HTTP :8767)
- Local-first meeting voice: PipeWire monitor audio -> energy VAD (1s pause =
  turn end) -> pre-synthesized acknowledgement plays immediately (<0.01s
  after turn-end decision) -> local whisper.cpp ASR (text only, audio never
  leaves the machine) -> local Ollama streaming generation, sentence-chunked
  -> local Piper TTS playback to virtual microphone.
- Barge-in: sustained speech (>~1s) during an answer stops playback, cancels
  generation/TTS queues, and returns to listening.
- AV-sync event log: sequence + utterance IDs, monotonic + wall timestamps,
  per-turn stage timings (`turn_summary`).
- ASR upgraded to whisper base + hotword prompt + correction dictionary
  (near-perfect on test terms, ~1.3s); first answer sentence 2.61–3.48s
  after turn-end decision (typical ~3.0s), down from 4.11s.
- Listening defaults off to avoid false triggers; enable per meeting.

### Known limitations
- Accessibility/vision/OCR workers are not yet spawned by the resident
  service main (health reports `not_started`).
- Full first answer sentence is not stably under 3s (local LLM variance);
  end-to-end speech-to-speech (~300ms) is not achievable with the current
  gateway/local stack.
- Real-meeting echo behaviour not yet measured; injected-audio tests pass.

## 0.1.0 — 2026-12-14

Initial delivery: 11 Rust crates (capture, accessibility, vision, OCR,
fusion, tracking, memory, API, runtime), till-core Python API on 8765,
unit/integration coverage, PARTIAL status honestly marked in README.

## 2.1.0 (2026-12-16)
- Middle-layer collection: unified hub (:8768) with Envelope/EventBus/
  module registry/permissions; desktop, meeting, browser, office, dev,
  phone (design + adb status), data modules. See middle/README.md.
