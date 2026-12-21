# VisionCore modules (minimal, independent)

Each module: own directory, interface contract in its README, own tests.
Not wired into production paths until real-machine validation on ai.

- `win-agent/` — Windows agent + UIA skeleton (Astra core, till tests).
  Contract aligned with middle layer :8770; serves :8771. Mock backend
  tested 8/8; UIA real-machine behavior NOT verified.
- `l0-score/` — L0 historical-edge validation scoring (Astra core +
  till integration fixes). Synthetic A/B only; NOT validated on real
  frames, no claim vs the real P@0.5=0.36 baseline. Tests 5/5.
- `meeting-structure/` — members/chat OCR-text structuring parser
  (AMD Qwen4 draft, till review). Synthetic samples; tests 23/23.
  Not yet wired into recognize.py.
- `review-20261220.md` — AMD-lane code review: P0 auth gaps on
  :8770/meeting-agent, P1/P2 list, minimal-modularization steps.

Open-source research that informed these: ../docs/oss-research-20261220.md
(OmniParser element table, pywinauto/FlaUI/Windows-MCP, OSWorld-G
evaluation, screenpipe design-only since its 2026 license change).

## P0 round 2026-12-21 (consult route, real-machine validated)
- `element-ref/` — stale-id-safe element references + resolve (Astra core). Tests 16/16.
- `action-verify/` — executed != verified expectation checks (Astra core). Tests 14/14.
- `trajectory/` — SQLite task/action/snapshot audit store. Tests 11/11.
- `input-guard/` — human-takeover detection, fail-closed. Tests 24/24.
- `rapid-ocr/` — RapidOCR preferred, tesseract fallback, backend labelled. Tests 7/7, ai real-desktop verified.
- `win-agent/` v0.2.0 — scoped window query, ref+expect act, input-state. Tests 46/46, guest verified (see REAL-VALIDATION-20261221.md).
- `review-20261221-p0.md` — AMD-lane review P0x4/P1x14; P0s fixed same round.

## mic / camera / console round 2026-12-22 (local only, ai off)
- `mic/` — capture (arecord/pw-record/mock) + EnergyVAD (>1s pause cuts)
  + whisper.cpp transcription interface. Default no save. Tests 34/34.
- `camera/` — V4L2 ffmpeg/mock/OpenCV-optional frames, snapshot, MJPEG.
  Default off. Tests 27/27.
- `console/` — multi-device sync floating-window UI (chat/content/
  camera/voice/api panels, toggleable) + stdlib HTTP/WebSocket server,
  token auth, camera gated by toggle. Tests 40/40.
- `API-mic-camera-console.md` — API contract summary.
- `review-20261222-mic-camera-console.md` — AMD-lane review P0x0/P1x16;
  P1s fixed same round (fake-success, camera-off gate, DoS bounds, Origin).
- NOT verified: real mic/camera hardware, real browser, real multi-device.
