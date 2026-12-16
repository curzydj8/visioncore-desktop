# VisionCore Meeting — one-key speak / verified chat / autonomous interaction

Born from the 2026-12-16 AIPOCH Workshop failure: raise-hand/unmute/play done
serially on the spot (skipped by host), speech not pre-synthesized, chat typed
character-by-character through an IME and sent as garbled half-sentence with
no pre-send check, and no autonomous reply (waited for human commands).
Core written by GPT-6.3 Astra; integrated/tested/deployed by till.

## What it does
- **One-key speak**: `prepare(script_id)` pre-synthesizes all segments to a
  sha256 cache and enters ARMED with a prompt card (points/segments/ETA).
  `speak()` then does raise-hand click -> unmute click -> play segments ->
  mute (finally, only if actually unmuted). Un-ARMED speak is rejected.
  Measured on ai machine (simulated buttons, real Piper + virtual-mic):
  trigger-to-first-sound 0.7ms; prepare cold 2.2s / warm cache 1ms.
- **Verified chat**: never types. Clipboard write (Gtk holder process, X11
  selection owner stays alive) -> readback SHA-256 -> click input -> Ctrl+V
  -> screenshot -> tesseract OCR (chi_sim+eng) -> head/tail 6-char windows
  must both appear -> only then Return. Any failure: no Enter, screenshot
  saved, state CHAT_BLOCKED. Measured in a simulated chat window: sent in
  1.7s after verification; OCR-mismatch and clipboard-mismatch unit tests
  prove Enter is not pressed.
- **Autonomous interaction**: `POST /auto {enabled}` + `POST /heard {text}`
  (or VOICE_AGENT_EVENTS_URL SSE). Rules: mentioned (till/张大伟/FBI-dave/
  助手), topic (VisionCore/中间层/课题/登记/Open-Science), question.
  Cooldown + self-trigger guard. Reply = cached ack segment + reply segment,
  pre-synthesized then one-key speak. Measured: first trigger
  heard-to-first-sound 1.86s (includes synthesis), cached repeat 1.8ms.
- **Prompt card + record expression**: prepare() emits the prompt card to
  status/log; `POST /record {seconds}` records from the VirtualMic source
  (what the meeting hears) to WAV, SIGINT-finalized. Measured 4s,
  RMS 1577 / peak 12770 while playing into virtual-mic.
- **Status visible**: HTTP :8769 `GET /` status page, `GET /status`,
  `GET /scripts`, `POST /prepare|/speak|/chat|/auto|/heard|/record|/abort`.
  Optional `MEETING_TOKEN` Bearer auth. Also reachable via middle hub
  :8768 `meeting` actions status/scripts/prepare/speak/chat/auto/heard/
  record/abort. systemd user unit `meeting-agent.service` (127.0.0.1:8769).

## Scripts
`scripts.json`: apology / intro / claim / experiment / questions /
self_deprecate / closing — the actual Workshop speech, pre-synthesizable.

## Calibration (required before real speak/chat)
Copy `config.example.json` to `config.json`, set raise_hand / mute_toggle /
chat_input to the real meeting-window coordinates
(`xdotool getmouselocation`), then set `"_calibrated": true`.
While `_calibrated` is false, clicks are refused — placeholder coordinates
can never fire.

## Honest limits
- Simulated-meeting verified only; not re-tested in a real Tencent Meeting
  with host permission flow. Button coordinates are brittle to window moves.
- This is still not ChatGPT Realtime: that is end-to-end speech-to-speech
  (~300ms, native barge-in/AEC/turn-taking). Ours is a local serial pipeline
  (VAD+ASR+LLM+TTS+GUI clicks), first answer sentence ~3s, rule-based
  autonomy, proper nouns still misheard. The middle layer fixes connection
  and verifiability; it does not make the model realtime.

## Dual channels + structured recognition (2.3.0, Astra design)
- **Audio/message independent**: `/reply {text,audio,chat}` runs message and
  audio in parallel threads with separate locks; gui_lock only wraps short
  GUI transactions (clicks/chat input), never synthesis/playback. Chat during
  audio playback is not blocked (unit-tested <1s while 1.2s playback runs).
- **Chat fast path**: clipboard -> paste -> Ctrl+A/Ctrl+C input readback
  exact compare -> Enter. OCR is async diagnostics only, never a send gate
  (2026-12-16 OCR false negative delayed a correct reply ~3 minutes).
  Readback mismatch still blocks Enter (no garbled half-sentences).
- **State-aware toggles**: hand/muted tracked internally, second speak does
  not toggle hand down; `POST /state_sync {hand_raised,muted}` to correct.
- **Echo suppression**: playback window +1.5s ignores heard triggers.
- **Watchdog**: auto reply deadline 55s (<60s bound), honest failed/queued.
- **Recognition** `GET /recognize` + `/recognize/elements|labels|members|chat|voice|window`:
  structured snapshot with source+confidence per field. Sources: AT-SPI
  (measured unavailable for wemeetapp Qt on ai), window geometry, calibrated
  regions + cropped region OCR (labels/members/chat heuristics), PipeWire
  nodes, voice-agent health/events, meeting-agent state. No cookies/local
  app databases read. Region boxes in config `regions` (calibrate per layout).
