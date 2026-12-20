# VisionCore L0 Scoring Improvement (Module B) — historical edge validation

Status: **synthetic-verified only, NOT real-frame verified.** ai machine was
unreachable this round; no claim against the real 2.6.0 baseline until the
ai validation below runs. Core algorithm authored by Astra
(`gpt-6.3-astra` via AIPOCH gateway, 2026-12-20), integrated/tested by till
(integration fixes listed below). Independent module: `meeting/tracking.py`
and `meeting/contours.py` are **not modified**; wiring into
`meeting/middle.py :8770 /contours` is a later, separately-approved step.

## Baseline being improved (real, ai, v2.6.0)

From `meeting/TRACKING-20261216.md`, 10 real frames, wmctrl truth:
v1 15.2 cand, P@0.5 0.159, R@0.5 1.0, R@0.8 0.06, meanIoU 0.674;
v2 `tracking.rescore` 4.4 cand, **P@0.5 0.36, R@0.5 1.0, R@0.8 0**;
tracked_confirmed P@0.5 0.33, R@0.5 0.9. Weakness: single-frame scoring —
a spurious line-pair box with strong borders *this* frame scores like a real
window, and an occluded real window loses its borders *this* frame.

## Idea

A real window border persists across frames; text rows, video content and
one-frame synthesis artefacts do not.

- `EdgeHistory(window=8, decay=0.85, tol=6)` — ring of the last N frames'
  merged h/v lines (same dict shapes as `contours.detect()`).
  `historical_support(box)` → per-border (top, bottom, left, right —
  baseline order) decay-weighted coverage + persistence (fraction of frames
  with coverage ≥ 0.5). ±tol absorbs border jitter.
- `rescore_v3(candidates, h_lines, v_lines, size, history=None,
  confirmed_boxes=())` — score = 0.42·current coverage + 0.27·historical
  coverage + 0.16·persistence + priors/track bonus − interior-line-density
  penalty; +0.20 rescue when ≥2 borders are historically persistent but
  currently weak (occlusion frame). Drop rules: mature history (≥3 frames)
  + near-zero historical support + strong current-only evidence + no track
  match ⇒ spurious, dropped; cold start (empty/short history) never
  penalises, behaves ~baseline. NMS IoU 0.6, cap 12, plus containment
  suppression (below). Every kept candidate carries `border_coverage`,
  `hist_coverage`, `persistence`, `score_v3`, `kept_reason` for audit.
- Synthetic harness (no OpenCV — not installed in this VM; numpy only):
  `make_frame` draws window rects + title bars + occluders + clutter rows;
  `extract_lines` gradient-run long-line extraction with contours-style
  collinear merging; `synth_candidates` line-pair synthesis mirroring
  contours channel B; `run_scenario` feeds frame sequences through
  extract → synth → rescore_v3 with history; `evaluate` one-to-one greedy
  precision/recall/mean-IoU at IoU 0.5 and 0.8 (same semantics as
  `tracking.evaluate_precision`).

## Synthetic evidence (2026-12-20, this VM)

`python3 test_l0_score.py` — **5/5 passed**: persistence 6/6 vs 1/6 frames
(with jitter), occlusion survival via history (kept, score > 0.45, beats
cold call), spurious current-only rejection under mature history + cold-start
retention, end-to-end determinism, blank-frame safety.
Final occluded frame: **P@0.5 = P@0.8 = 0.667, R@0.5 = R@0.8 = 1.000, 3 candidates.**

`python3 bench_synthetic.py` — A/B vs baseline `tracking.rescore` on identical
frames/lines/candidates (6 frames, 2 windows, jitter, clutter, frame-6 occluder):

| frame | synth | v2 n, P@.5/R@.5, P@.8/R@.8 | v3 n, P@.5/R@.5, P@.8/R@.8, meanIoU |
|---|---|---|---|
| 0–4 clean | 3 | 3, 0.667/1.0, 0.667/1.0 | 2, **1.000/1.0, 1.000/1.0**, 0.974–0.993 |
| 5 occluded | 6 | 4, 0.500/1.0, 0.250/0.500 | 3, **0.667/1.0, 0.667/1.0**, 0.991 |

Clean-frame gain is containment suppression removing the merged mega-box
(borders borrowed from both windows); occluded-frame gain is the exact box
surviving at IoU ≥ 0.8 where v2 keeps a worse box. **Synthetic frames are
far cleaner than a real desktop** (exact borders, no text/video gradients) —
these numbers prove mechanism, not real precision. Do not quote them as
improvement over the real P@0.5 = 0.36.

## Integration fixes by till (Astra v1 → shipped)

Astra v1 passed 3/5 tests. Diagnosed and fixed during integration:
nearest (was farthest/screen-edge) right-edge snap; aspect guard aligned to
baseline [0.5, 3.2] (was [1.1, 5.5], rejected a 440×470 window); border
order top/bottom/left/right; global-greedy `evaluate`; union-extent fallback
for occlusion-truncated borders + 30 px snap limit (contours.py rules);
containment suppression (drop box containing ≥2 stronger inner boxes —
2-inner requirement so a real back window with one front window survives);
one test's semantics fixed (1-of-6-frames history). Astra's fix-round v2
was **rejected**: it rewrote the API and imported `cv2` (explicitly excluded,
unavailable here). Archived prompts/responses:
`~/workspace/visioncore/astra-modules-20261220/` (outside repo).

## Known gaps / risks

- No real-frame numbers; thresholds (0.30 weak, 0.12 spurious, weights) are
  uncalibrated against real desktops. Moving windows: history tol 6 px and
  decay 0.85 may penalise fast drags; unmeasured.
- Interior-density penalty fires on title bars (synthetic `kept_reason`
  shows it on true windows); score still wins there, but real title/tab
  strips need calibration.
- Containment suppression could drop a real back window containing two
  strong front windows; needs real-scene check (VM window + meeting + chat).
- `extract_lines`/`synth_candidates` are test harness, not a contours.py
  replacement (no Canny/Hough); production path would feed real
  `contours.detect()` lines + candidates into `EdgeHistory`/`rescore_v3`.

## Real validation checklist (pending, ai)

1. Feed `contours.detect()` output per frame into `EdgeHistory` +
   `rescore_v3` alongside v2 (additive fields only, like channel C did).
2. `validate_tracking.py`-style run, ≥10 frames, wmctrl truth: report
   v2 vs v3 candidates, P/R@0.5, P/R@0.8, meanIoU, latency. Accept only if
   R@0.5 does not drop and P@0.5 improves; else keep v2, report breakpoint.
3. Scenes: occluded meeting, window drag, video playing, blank desktop.

## Borrowed ideas / attribution

- Multi-frame edge persistence ≈ temporal-consistency / track-before-detect
  idea (general technique, no code copied).
- Line merging + line-pair synthesis mirror `meeting/contours.py` channel B
  (Astra, 2026-12-16); scoring structure extends `meeting/tracking.py`
  `rescore` channel C; evaluate semantics mirror `evaluate_precision`.
