#!/usr/bin/env python3
"""Real-frame A/B on ai: v2 tracking.rescore vs v3 l0_score.rescore_v3.

Run ON ai (OpenCV, scrot, wmctrl, DISPLAY=:0), from repo root or anywhere:
  python3 modules/l0-score/validate_real.py [frames=20]
Truth = wmctrl -lG windows >=200x150 (same as validate_tracking.py).
Both scorers get identical contours.detect() candidates/lines per frame;
v3 additionally gets EdgeHistory of previous frames' lines (added AFTER
scoring, so history never contains the current frame).
Prints JSON summary + per-frame rows. Real desktop only; scene depends on
what is open -- record truth_last alongside numbers.
"""
import json, os, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "meeting"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import contours, tracking  # noqa: E402
from l0_score import EdgeHistory, rescore_v3  # noqa: E402

FRAMES = int(sys.argv[1]) if len(sys.argv) > 1 else 20
ENV = {**os.environ, "DISPLAY": ":0"}


def truth():
    out = subprocess.run(["wmctrl", "-lG"], env=ENV, capture_output=True,
                         text=True, timeout=5).stdout
    rows = []
    for line in out.splitlines():
        p = line.split(None, 7)
        if len(p) < 8:
            continue
        x, y, w, h = map(int, p[2:6])
        if w >= 200 and h >= 150 and p[7] not in ("Desktop",):  # desktop root window is not a target
            rows.append({"title": p[7][:40], "box": [x, y, x + w, y + h]})
    return rows


def main():
    tr = tracking.Tracker()
    hist = EdgeHistory(window=8, decay=0.85, tol=6)
    agg = {"v1": [], "v2": [], "v3": []}
    lat = {"detect": [], "v2": [], "v3": []}
    for i in range(FRAMES):
        subprocess.run(["scrot", "-o", "/dev/shm/vc-val3.png"], env=ENV,
                       capture_output=True, timeout=5)
        t = truth()
        t0 = time.time()
        res = contours.detect("/dev/shm/vc-val3.png")
        lat["detect"].append((time.time() - t0) * 1000)
        t0 = time.time()
        v2 = tracking.rescore(res["window_candidates"], res["h_lines"],
                              res["v_lines"], res["size"], tr.confirmed_boxes())
        lat["v2"].append((time.time() - t0) * 1000)
        tr.update(v2)
        t0 = time.time()
        v3 = rescore_v3(res["window_candidates"], res["h_lines"],
                        res["v_lines"], res["size"], history=hist,
                        confirmed_boxes=tr.confirmed_boxes())
        lat["v3"].append((time.time() - t0) * 1000)
        hist.add_frame(res["h_lines"], res["v_lines"])
        for name, cands in (("v1", res["window_candidates"]),
                            ("v2", v2), ("v3", v3)):
            ev = contours.evaluate(cands, t)
            pr = tracking.evaluate_precision(cands, t, 0.5)
            agg[name].append({**ev, "precision_0.5": pr["precision"],
                              "truth": len(t)})
        time.sleep(0.2)
    summary = {}
    for name, rows in agg.items():
        n = len(rows) or 1
        summary[name] = {
            "avg_candidates": round(sum(r["candidate_count"] for r in rows) / n, 2),
            "precision_0.5": round(sum(r["precision_0.5"] for r in rows) / n, 3),
            "recall_0.5": round(sum(r["recall_iou0.5"] for r in rows) / n, 3),
            "recall_0.8": round(sum(r["recall_iou0.8"] for r in rows) / n, 3),
            "mean_best_iou": round(sum(r["mean_best_iou"] for r in rows) / n, 3)}
    print(json.dumps({
        "frames": FRAMES, "truth_last": truth(),
        "latency_ms_avg": {k: round(sum(v) / len(v), 1) for k, v in lat.items()},
        "summary": summary,
        "v3_mature_frames_only": {
            k: round(sum(r[{"avg_candidates": "candidate_count"}.get(k, k)]
                         for r in agg["v3"][3:]) / max(1, len(agg["v3"][3:])), 3)
            for k in ("candidate_count", "precision_0.5", "recall_iou0.5",
                      "recall_iou0.8", "mean_best_iou")},
    }, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
