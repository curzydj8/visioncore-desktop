# VisionCore P0 real-machine validation 2026-12-21

Route: three-model consult (consult-20261221) P0 list. Astra wrote
element-ref + action-verify core; AMD lane reviewed (review-20261221-p0.md,
P0x4/P1x14, all P0 + key P1 fixed with regression tests); till integrated.

Tests (local VM and ai machine, identical): element-ref 16, action-verify
14, trajectory 11, input-guard 24, rapid-ocr 7, win-agent 46 = 118/118 OK.

## ai machine (Linux/X11)
- rapidocr-onnxruntime 1.2.3 installed; real desktop screenshot OCR:
  RapidOCR warm 0.21s, date/time/icons correct; tesseract 0.50s garbled
  date, missed items. Chinese rendered text: RapidOCR exact phrases.
- InputGuard LinuxBackend real sample: state idle, mouse/foreground read
  via xdotool, check allowed. (Human-takeover on real desktop not staged.)
- TrajectoryStore real DB smoke: stats verification_rate 0.5 with one
  verified + one failed action; unverified never counted as success.
- Modules synced to ~/VisionCore/modules/ on ai.

## Windows guest (win10 KVM, win-agent v0.2.0 deployed, hash-verified)
- GET /windows: 7 windows, 56-130ms. Full /elements: 87 elements 0.44s
  (near-empty desktop; old 2.7-4.4s heavy-desktop case NOT reproduced).
  Scoped ?window=Notepad: 27 elements, 0.12s warm (~1/3.6 of full).
- /find edit element: 0.105s, patterns=[value].
- Forged stale ref act: executed=False, ok=False (ref_gone). No action.
- type + expect value_equals correct: executed/verified/ok all True,
  readback identical. Deliberately wrong expect: executed=True,
  verified=False, ok=False. False success = 0 in this checklist.
- GET /input-state FAILED on guest: GetTickCount called on user32
  (it is kernel32). Fixed in repo after validation.
- REDEPLOY + RE-VERIFY 2026-12-21 22:54 CST (Zhang: Hide.me exited,
  guest SSH unblocked): fixed win_agent.py (md5
  a8233e6cb25f4b7099ccde2e61c1c4b4, hash-matched repo/ai/guest) scp'd
  to guest (old backed up win_agent.py.bak-20261221-pre-inputstate-fix;
  read-only attrib from ISO copy cleared), VisionCoreWinAgent task
  restarted, /health ok v0.2.0 uia. /input-state now ok: idle_ms
  192610→281297 across checks, foreground_window reported, ~0.4ms.
  element-ref re-verify: forged stale ref click executed=False
  ok=False ref_gone. action-verify re-verify (Notepad edit, interactive
  session): type+expect correct executed/verified/ok True readback
  identical; deliberately wrong expect executed=True verified=False
  ok=False. False success = 0. Notepad closed unsaved, test task removed.
- Old agent backed up in guest (win_agent.py.bak-20261221-pre-v020);
  agent left running, Notepad closed unsaved.

## Not proven / owed
- Heavy-desktop scoped-query timing vs old 3s full-tree.
- VISIONCORE_WIN_TOKEN still unset (loopback only; non-loopback bind
  now refuses without token).
- Real-meeting autonomy: still NOT proven. This round is foundation:
  verify loop, stale-id, scoped query, RapidOCR, trajectory, InputGuard.
