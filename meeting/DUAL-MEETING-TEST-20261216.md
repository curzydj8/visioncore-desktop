# Dual-system meeting test — 2026-12-16 night

Real meeting, not simulation. Windows 10 VM (host, Tencent Meeting
3.50.0.441) + Ubuntu host (FBI-dave) in the same meeting
365 713 546, members=2.

## What was fixed
- Windows "choose audio" popup: middle-layer local click
  `POST :8770/act {"kind":"click","x":512,"y":464}` dismissed it,
  mic on. Earlier failures were wrong payload schema / coordinates,
  not the guest.
- Ubuntu join dialog: window must be activated (wmctrl -i -a)
  before the join click registers.
- Calibrated coordinates (1024x768, chat/members panel open):
  raise_hand [272,690], chat_input [800,640],
  mute_toggle [868,695] is the members-panel unmute button.

## Measured
- Ubuntu chat send: 1444ms and 1373ms, input-readback verified,
  visible in Windows chat panel.
- Windows chat send: IME typing garbles (same breakpoint as Ubuntu);
  clean English after IME switch delivered.
- Ubuntu one-key speak intro: trigger-to-first-sound 107.5ms,
  hand raised + mic on visible both sides.
- Ubuntu speak claim: trigger-to-first-sound 0.3ms (hand already up).
- ai machine shutdown timer set 2026-12-17 00:00 CST
  (systemd ai-midnight-shutdown.timer).

## Remaining breakpoints
- Windows guest has no middle-layer agent yet; actions go through
  virt-manager host clicks. Guest agent injection is next.
- Members/chat recognition still region-OCR (Qt exposes no AT-SPI).
- IME typing must never be used for chat on either system;
  clipboard paste + readback only.
