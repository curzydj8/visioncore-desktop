#!/usr/bin/env python3
"""SYNTHETIC A/B: baseline tracking.rescore (v2) vs l0_score.rescore_v3.

Same synthetic frames, same extracted lines, same synth candidates for both.
6 frames 1024x768, 2 windows with +-2px jitter, clutter rows, frame 6 an
occluder covers window 1's bottom-right. NOT real-frame evidence: real
baseline (ai, 2.6.0) is v2 P@0.5=0.36 R@0.5=1.0 R@0.8=0; v3 has no real
numbers until validated on ai against wmctrl truth.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "meeting"))
import tracking  # noqa: E402
from l0_score import (EdgeHistory, evaluate, extract_lines, make_frame,  # noqa: E402
                      rescore_v3, synth_candidates)

SIZE = (1024, 768)
TRUTH = [[60, 100, 500, 430], [550, 180, 990, 650]]


def main():
    hist = EdgeHistory()
    print("frame synth | v2 n P@.5 R@.5 P@.8 R@.8 | v3 n P@.5 R@.5 P@.8 R@.8 meanIoU")
    for i in range(6):
        j = (-2, -1, 0, 1, 2, 0)[i]
        windows = [[x0 + j, y0 + j, x1 + j, y1 + j] for x0, y0, x1, y1 in TRUTH]
        frame = make_frame(SIZE, windows,
                           [[380, 330, 530, 500]] if i == 5 else [],
                           [(TRUTH[0], 8), (TRUTH[1], 8)], seed=20 + i)
        hs, vs = extract_lines(frame)
        cands = synth_candidates(hs, vs, SIZE)
        v2 = tracking.rescore([dict(c) for c in cands], hs, vs, SIZE)
        v3 = rescore_v3(cands, hs, vs, SIZE, hist)
        e = lambda v, t: tracking.evaluate_precision(  # noqa: E731
            v, [{"box": b} for b in TRUTH], t)
        m = evaluate(v3, TRUTH)
        print(f"{i}     {len(cands)}     | {len(v2)}  {e(v2, .5)['precision']:.3f} "
              f"{e(v2, .5)['recall']:.3f} {e(v2, .8)['precision']:.3f} "
              f"{e(v2, .8)['recall']:.3f} | {len(v3)}  {m['precision@0.5']:.3f} "
              f"{m['recall@0.5']:.3f} {m['precision@0.8']:.3f} "
              f"{m['recall@0.8']:.3f} {m['mean_iou@0.5']:.3f}")
        hist.add_frame(hs, vs)


if __name__ == "__main__":
    main()
