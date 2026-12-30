# VisionCore P0 real-machine validation 2026-12-30 (win-agent v0.3.0)

Guest: win10 KVM on ai (1024x768), zhang console session. Premise check:
guest was shut off and win-agent not running (one-time scheduled task
from 2026-12-20); started guest, deployed, and converted the task to
on-logon. Desktop was idle throughout (input-state idle minutes,
nobody operating); v2rayN/hide.me autostart windows minimized/dismissed,
not closed (hide.me main window closed once at 150% DPI).

Deploy: old win_agent.py backed up on guest
(`win_agent.py.bak-20261230-pre-p0`, md5 a8233e6c… = 2026-12-21 build),
new v0.3.0 hash-matched repo/ai/guest at each redeploy. Bat backed up
(`run_win_agent.bat.bak-20261230`). Tests: win-agent 58/58, eval 8/8.

## Verified on guest
- /health: version 0.3.0, backend uia, screen 1024x768,
  dpi_scale 1.0 / 1.25 / 1.5 across scaling cycles, dpi_aware true
  (SetProcessDpiAwarenessContext in-process; checklist item done in
  code, not startup script). Physical size unchanged at 125%/150%.
- WIN_TOKEN: generated on ai (`~/VisionCore/.win_token`, 600, value
  nowhere in repo/chat), guest bat sets env + binds 0.0.0.0:8771
  (libvirt NAT, reachable from ai host only). No-token and wrong-token:
  /elements /windows /find /input-state /act all 401; /health open.
  console/executor WinAgentClient.from_env with Bearer: health/find/
  act all pass; without token 401.
- Drag + colour (Paint, maximized): 5 colours (red/orange/yellow/
  green/blue) click swatch → 1 drag act (20 waypoints, 80→500px) →
  pixel_color expect exact RGB, max_channel_diff 0, verified true.
  Deliberate wrong-colour expect: executed true, verified false,
  ok false. One drag act replaces the 660-click stroke pattern
  (≥80% reduction claim holds; drag act 0.43s at duration_ms=400).
- Key combos: Ctrl+S in Notepad opened Save-As, verified via
  element_appears (scope must be the owner window 记事本, the dialog
  is its child, not a top-level window); saved
  `C:\Users\zhang\p0-verify-20261230.txt`, content read back exact.
  Alt+F4 closed Notepad and Edge, element_gone verified.
  Ctrl+T/Ctrl+W/Ctrl+Shift+T in Edge: tab count 1→2→1→restored.
- norm1000: click (669,83)→(684,64) black swatch + norm drag →
  black stroke pixel verified at 100%; norm click (391,521)→(400,400)
  landed in Notepad + pixel_color white verified at 125% and 150%.
- reload_query_bench scoped find x20: Notepad warm p95 106ms @100%,
  117ms @125% (acceptance <500ms PASS for normal apps). Heavy WPF
  window (v2rayN, ~436 elements): warm p95 2680ms, full-desktop find
  p95 3107ms — FAIL, bottleneck is per-element pattern probing in
  _uia_entry (8 Get*Pattern COM calls + value per element). First
  /windows after restart took 6.5s (cold UIA).
- Type+expect value round-trip verified at 100% and 125%.

## Bugs found on guest, fixed + regression tests
1. SendKeys dialect: combo conversion emitted pywinauto syntax
   (`^s`); uiautomation wants `{Ctrl}s`. `^s` typed literal "^s"
   into Notepad (value read back `^sP0…^s`). Now dialect-aware
   (uiautomation `{Ctrl}s/{Alt}{F4}/{BACK}/{PAGEUP}`, pywinauto
   `^s/%{F4}/{BACKSPACE}/{PGUP}`); raw SendKeys from console/executor
   (`{LWIN}r`, `notepad{ENTER}`) passes through. NOTE: checklist
   said sendkeys=^s — that assumption was wrong for this backend.
2. Drag: `ReleaseMouse(x, y)` TypeError (takes only waitTime);
   button stayed held. Fixed to ReleaseMouse(waitTime=0).
3. Latency: uiautomation default 0.5s waits — drag took 13.9s,
   then 3.4s (MoveTo animation), now 0.43s (moveSpeed=0,
   waitTime=0, paced by duration_ms). Coordinate click 0.56→0.12s,
   key act ~0.55→0.07-0.35s (waitTime=0.05).

## Not verified / owed
- Grounding eval set: still 25 synthetic seeds; ≥50 real cases each
  for desktop/browser/meeting not collected; no point-in-box rate
  by DPI (100/125/150 functional coordinate checks above are not a
  grounding benchmark). Task set 20: initial_state not defined, not run.
- Heavy-window scoped query p95 <500ms fails (v2rayN 2.68s);
  needs _uia_entry pattern-probe optimization or lazy patterns.
- Agent autostart after reboot works but first health took ~1-5 min
  under boot load (autostart apps competing); cmd console window
  covers desktop until minimized.
- Real-meeting autonomy still NOT proven.
