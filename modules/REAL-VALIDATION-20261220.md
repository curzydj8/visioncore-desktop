# Real-machine validation — 2026-12-20 evening (ai online)

ai up 42min at start; VisionCore 8765-8770 + ai-control 8000 listening.
Windows guest (win10) and android guest both shut off — win-agent NOT
deployed, checklist pending guest start (not started unasked).

## 1. P0 auth — FIXED + deployed + verified

- `meeting/middle.py` (:8770): Bearer token required on everything except
  minimal `/health` (`{ok,auth_required,frame_seq,fps}`); full state,
  `/contours`, `/events`, `/recent`, `POST /act` all 401 without/with
  wrong token, 200 with token. Token = `VISIONCORE_TOKEN` env (same as
  :8766), injected via systemd `EnvironmentFile=~/.config/visioncore/env`
  (600), never hard-coded. No token configured => deny all but minimal
  health, unless `VC_ALLOW_NO_AUTH=1` explicit (dev only).
  click/key now report real xdotool returncode instead of constant ok.
- `meeting/meeting_agent.py` (:8769): auth ON by default
  (`MEETING_TOKEN` or shared `VISIONCORE_TOKEN`), hmac.compare_digest;
  no token => deny unless `VC_ALLOW_NO_AUTH=1`. Was: unset => allow all.
- Callers updated in same switch: middle `state_loop`/`act` forward token
  to :8769; hub `meeting_handler` sends token (hub unit now also loads
  `visioncore/env`). Verified live: hub `/v1/invoke` meeting status 200,
  middle health shows meeting state populated, no-token 401s as above.
  Units restarted: meeting-agent, visioncore-middle, visioncore-hub all
  active. Pre-change backup on ai: `~/VisionCore/backups-20261220191055/`.

## 2. l0-score real frames — v3 does NOT beat v2, NOT wired

`modules/l0-score/validate_real.py` on ai, 20 frames/scene, wmctrl truth
(>=200x150, Desktop root excluded), identical detect() candidates/lines
for both scorers; v3 history = previous frames only.

Scene A (Thunar + 2 xterm overlapping, top window front):
v1 20.0 cand P@0.5 0.150 R@0.5 1.0 R@0.8 0.667;
v2 10.05 cand P@0.5 0.313 R@0.5 1.0 R@0.8 0.567 meanIoU 0.792;
v3 9.9 cand P@0.5 0.275 R@0.5 0.95 R@0.8 0.584 (mature frames only:
P@0.5 0.288 R@0.5 1.0 R@0.8 0.608). Latency detect 92ms, v2 0.9ms,
v3 11.7ms.

Scene B (Thunar raised, occluding both xterms):
v2 6.9 cand P@0.5 0.291 R@0.5 0.667 R@0.8 0.333;
v3 8.65 cand P@0.5 0.236 R@0.5 0.65 R@0.8 0.333.

Acceptance rule (module README): R@0.5 not drop AND P@0.5 improve.
v3 fails on precision in both scenes => production stays v2
(tracking.rescore in middle /contours unchanged). Synthetic gains did
not transfer: real borders are weaker/noisier, history keeps spurious
boxes alive. Next: calibrate thresholds on saved real frames or drop
containment/history rescue; do not wire as-is.

## 3. meeting-structure real OCR replay — NOT wired

Replayed 2026-12-16 cached real frames on ai (tesseract chi_sim+eng
psm6, calibrated members/chat regions cropped from chat-*.png dual-
meeting frames + region-*-crop.png). Real OCR at 1024x768 is mostly
garbage (names unreadable: "HERR", "一 oOo x"); neither parser recovers
truth. New parser emits fewer false members (e.g. 6 vs old 13, 5 vs 10,
3 vs 6) but chat side emits unknown-kind spam where old emitted nothing
(10 vs 0, 7 vs 0). Bottleneck is OCR quality/region calibration, not
parsing. Decision: do not wire into recognize.py until a real meeting
panel sample with readable OCR exists; module stays standalone, tests
23/23. Wiring point remains recognize.parse_* (additive, fallback flag).

## 4. win-agent — pending

win10 guest shut off; skeleton copied to ai `~/VisionCore/modules/`
for later transfer. UIA checklist (module README) not run. No Windows
support claim.

## Still missing

- Real meeting proof (unchanged): no live meeting this round.
- win-agent UIA real run; l0 v3 calibration or abandonment;
  meeting-structure readable-OCR sample; P1 items from review
  (heard blocking, abort race, seq cap, TRACKER lock, error fields).
