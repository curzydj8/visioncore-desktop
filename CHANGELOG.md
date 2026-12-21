# Changelog

## Unreleased — 2026-12-22 (mic / camera / console, local only)

- `modules/mic/`: capture + EnergyVAD (>1s pause) + whisper.cpp interface (Astra core). Tests 34/34.
- `modules/camera/`: V4L2/mock frames, snapshot, MJPEG (Astra core). Tests 27/27.
- `modules/console/`: multi-device sync floating-window UI + stdlib WS server (Astra core). Tests 40/40.
- AMD review P0x0/P1x16, P1s fixed. ai machine off: real hardware/browser/multi-device NOT verified.

## Unreleased — 2026-12-20 (minimal modules; evening real-machine round)

- P0 auth fixed+deployed on ai: middle :8770 and meeting-agent :8769
  require Bearer VISIONCORE_TOKEN (env, systemd EnvironmentFile);
  no-token 401 verified, hub/middle callers updated. See
  modules/REAL-VALIDATION-20261220.md.
- l0-score real-frame A/B (20f x2 scenes): v3 P@0.5 0.275/0.236 vs
  v2 0.313/0.291 — v3 NOT wired, production stays v2.
- meeting-structure real OCR replay: OCR too degraded, NOT wired.
- win-agent: Windows guest off, UIA checklist pending.

- `modules/win-agent/`: Windows agent + UIA skeleton (Astra core),
  :8771 contract aligned with :8770, mock backend tests 8/8.
- `modules/l0-score/`: historical-edge validation scoring, synthetic
  A/B only (clean P@0.5 0.667->1.000, occluded P@0.8 0.250->0.667);
  no claim against real-frame baseline. Tests 5/5.
- `modules/meeting-structure/`: members/chat structuring parser
  (AMD lane), synthetic samples, tests 23/23.
- `modules/review-20261220.md`: review with P0 auth gaps; minimal
  modularization steps. `docs/oss-research-20261220.md`: OSS survey.
- ai machine unreachable this round: all of the above is local-only,
  real-meeting capability still NOT proven.

## 2.6.0 — 2026-12-16 (L0 tracking + score tightening)

- `meeting/tracking.py`: cross-frame tracker (greedy IoU>=0.3 association
  per Astra review, confirm 2 hits, 5-miss tolerance, EMA smoothing,
  stable IDs) + candidate rescoring (continuous border coverage, <2
  strong borders dropped unless matching a confirmed track, NMS 0.6).
- ai machine real-frame validation (10 frames, wmctrl truth): v1
  15.2 candidates, precision@0.5 0.159, recall@0.5 1.0 -> v2
  4.4 candidates, precision@0.5 0.36, recall@0.5 1.0 (not dropped),
  mean best IoU 0.674 -> 0.644, latency avg 69ms. Tracked-confirmed
  recall@0.5 0.9 (confirmation delay). See meeting/TRACKING-20261216.md.
- Middle layer `:8770 GET /contours` returns window_candidates_v2 +
  tracked_windows (additive, 2.5.0 fields unchanged); deployed on ai.

## 2.5.0 — 2026-12-16 (L0 contour foundation)

- `meeting/contours.py`: L0 contour lines — Canny + contours + rectangle
  candidates + Hough long lines + line-pair synthesis for occluded
  windows (Astra dual-channel review), IoU evaluation vs wmctrl truth.
- ai machine measured: occluded recall IoU>=0.5 went 0.0 -> 1.0
  (mean best IoU 0.694, 54-68ms); precision still weak (11-12 candidates
  for ~3 windows), IoU>=0.8 recall 0 when occluded. See
  `meeting/CONTOURS-L0-20261216.md`.
- Middle layer `:8770 GET /contours` deployed on ai; tests 3/3.

## 2.4.0 — 2026-12-16 (layered recognition)

- `meeting/layers.py`: L1 framework regions (line/box segmentation),
  L2 OCR text with boxes, L3 color/state-color analysis, L4 meeting
  semantics, L5 temporal diff; `annotate()` draws L1+L2 overlays.
- Measured on ai machine with a real Windows VM Tencent Meeting frame:
  48 L1 regions, 61 L2 words, 1.12s full snapshot; unit tests 2/2.
- Dual-system (Ubuntu + Windows VM) same-meeting 5-minute test NOT yet
  verified: Windows Tencent Meeting installed and launched, blocked at
  phone-binding login which only the account owner can complete.

## 2.3.0 — 2026-12-16

Meeting dual-channel reply + structured Tencent Meeting recognition
(Astra strong-reasoning design, till integration/tests):
- Audio and message replies are independent parallel channels (`/reply`
  async job); gui_lock only wraps short GUI transactions, synthesis and
  playback never block chat. Chat fast path = clipboard paste + input
  readback exact compare; OCR demoted to async diagnostics (its false
  negative delayed a correct reply ~3 minutes in a real meeting).
- State-aware raise-hand/mute (no blind toggle), echo-suppression window,
  55s auto-reply watchdog (<60s bound, honest failure reporting).
- `GET /recognize` structured snapshot: window/elements/labels/members/
  chat/voice/controls with source+confidence. AT-SPI measured unavailable
  for wemeetapp (Qt) on ai machine; fallback calibrated regions + cropped
  OCR + PipeWire + voice-agent events. No credentials/local DBs read.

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

## 2.2.0 — 2026-12-16 (meeting module, Workshop failure-driven)
- New `meeting/` module (core by GPT-6.3 Astra, integrated/tested by till),
  HTTP :8769, systemd user unit `meeting-agent`, hub `meeting` actions
  extended (status/scripts/prepare/speak/chat/auto/heard/record/abort).
- One-key speak state machine IDLE->PREPARING->ARMED->RAISING->UNMUTING->
  SPEAKING->MUTING->IDLE: prepare() pre-synthesizes all segments (sha256
  cache) + prompt card; speak() raise/unmute/play/mute in one trigger.
  ai-machine simulated meeting (real Piper/virtual-mic): trigger-to-first-
  sound 0.7ms, prepare cold 2.2s / warm 1ms.
- Verified chat: clipboard paste only (never IME typing), readback SHA-256,
  screenshot + OCR head/tail windows must pass before Return; failure =
  CHAT_BLOCKED, no Enter, screenshot kept. Simulated chat window sent 1.7s.
- Autonomous interaction: mentioned/topic/question rules with cooldown and
  self-trigger guard, ack-first reply; heard-to-first-sound 1.86s first
  trigger, 1.8ms cached. Prompt card on prepare; /record captures the
  VirtualMic source (4s RMS 1577 measured).
- Safety: uncalibrated coordinates (`_calibrated:false`) refuse clicks;
  raise-hand failure never clicks mute; optional MEETING_TOKEN auth.
- Known limits: simulated-meeting verified only, not re-tested in a real
  host-permission meeting; still a serial local pipeline, not end-to-end
  realtime speech-to-speech.
