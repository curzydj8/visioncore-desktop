#!/usr/bin/env python3
"""Synthetic tests for tracking.py (pure Python, no OpenCV needed).

SYNTHETIC ONLY: candidate sequences are hand-built, not real frames.
Real-frame validation on ai (wmctrl truth) is still required.
"""
import tracking

SIZE = [1024, 768]
H = [{"y": 80, "x0": 100, "x1": 900, "length": 800},
     {"y": 700, "x0": 100, "x1": 900, "length": 800},
     {"y": 200, "x0": 300, "x1": 1024, "length": 724},
     {"y": 719, "x0": 300, "x1": 1024, "length": 724}]
V = [{"x": 100, "y0": 80, "y1": 700, "length": 620},
     {"x": 900, "y0": 80, "y1": 700, "length": 620},
     {"x": 300, "y0": 200, "y1": 719, "length": 519}]


def cand(box, source="line_pair", score=0.7, rect=0.0):
    return {"box": box, "source": source, "score": score, "rectangularity": rect}


def test_rescore_drops_weak_and_duplicates():
    cands = [cand([100, 80, 900, 700]),                 # real, 4 borders
             cand([110, 90, 890, 690]),                 # near-duplicate
             cand([0, 300, 1024, 500]),                 # no border support
             cand([300, 200, 1024, 719], "contour", 0.8, 0.9)]  # front win
    out = tracking.rescore(cands, H, V, SIZE)
    boxes = [tuple(c["box"]) for c in out]
    assert (100, 80, 900, 700) in boxes, out
    assert (0, 300, 1024, 500) not in boxes, out
    assert len(out) <= 3, out


def test_tracker_id_stable_and_jitter_smoothed():
    tr = tracking.Tracker()
    jitter = [[100, 80, 900, 700], [104, 78, 896, 704], [97, 83, 903, 697],
              [102, 81, 898, 702], [99, 79, 901, 699]]
    ids, boxes = [], []
    for b in jitter:
        tracks = tr.update([cand(b)])
        assert len(tracks) == 1, tracks
        ids.append(tracks[0]["id"]); boxes.append(tracks[0]["box"])
    assert len(set(ids)) == 1, ids                     # ID kept 5/5 frames
    assert tracks[0]["state"] == "confirmed"
    raw_span = max(b[0] for b in jitter) - min(b[0] for b in jitter)
    sm_span = max(b[0] for b in boxes[2:]) - min(b[0] for b in boxes[2:])
    assert sm_span < raw_span, (sm_span, raw_span)     # EMA cuts jitter


def test_occlusion_miss_tolerance_and_expiry():
    tr = tracking.Tracker(max_misses=5)
    for _ in range(3):
        tr.update([cand([100, 80, 900, 700])])
    tid = tr.tracks[0]["id"]
    for _ in range(5):                                  # occluded 5 frames
        tracks = tr.update([])
    assert tracks and tracks[0]["id"] == tid and tracks[0]["misses"] == 5
    tracks = tr.update([])                              # 6th miss: expired
    assert tracks == [], tracks
    # reappearing after expiry gets a NEW id (honest, not resurrected)
    tracks = tr.update([cand([100, 80, 900, 700])])
    assert tracks[0]["id"] != tid


def test_precision_one_to_one():
    cands = [cand([100, 80, 900, 700]), cand([105, 85, 895, 695]),
             cand([0, 0, 400, 300])]
    truth = [{"title": "win", "box": [100, 80, 900, 700]}]
    ev = tracking.evaluate_precision(cands, truth, 0.5)
    assert ev["tp"] == 1 and ev["precision"] == round(1 / 3, 3), ev
    assert ev["recall"] == 1.0, ev


if __name__ == "__main__":
    test_rescore_drops_weak_and_duplicates()
    test_tracker_id_stable_and_jitter_smoothed()
    test_occlusion_miss_tolerance_and_expiry()
    test_precision_one_to_one()
    print("4/4 tracking synthetic tests passed")
