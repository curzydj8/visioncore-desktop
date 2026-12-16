#!/usr/bin/env python3
"""Real-frame validation on ai: 2.5.0 candidates vs v2 rescore+tracking.

Run ON ai (needs OpenCV, scrot, wmctrl, DISPLAY=:0):
  cd ~/visioncore/meeting && python3 validate_tracking.py [frames=10]
Prints JSON: per-version precision/recall(IoU>=0.5,>=0.8)/mean best IoU/
latency vs wmctrl truth, plus track ID stability and box jitter (px).
Truth = wmctrl -lG windows >=200x150 (same口径 as CONTOURS-L0 report).
"""
import json, os, subprocess, sys, time

import contours
import tracking

FRAMES = int(sys.argv[1]) if len(sys.argv) > 1 else 10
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
        if w >= 200 and h >= 150:
            rows.append({"title": p[7][:40], "box": [x, y, x + w, y + h]})
    return rows


def main():
    tr = tracking.Tracker()
    agg = {"v1": [], "v2": [], "tracked_confirmed": []}
    lat = []
    id_history, box_history = {}, {}
    for i in range(FRAMES):
        subprocess.run(["scrot", "-o", "/dev/shm/vc-val.png"], env=ENV,
                       capture_output=True, timeout=5)
        t = truth()
        t0 = time.time()
        res = contours.detect("/dev/shm/vc-val.png")
        tight = tracking.rescore(res["window_candidates"], res["h_lines"],
                                 res["v_lines"], res["size"],
                                 tr.confirmed_boxes())
        tracks = tr.update(tight)
        lat.append(round((time.time() - t0) * 1000, 1))
        confirmed = [x for x in tracks if x["state"] == "confirmed"]
        for name, cands in (("v1", res["window_candidates"]),
                            ("v2", tight),
                            ("tracked_confirmed", confirmed)):
            ev = contours.evaluate(cands, t)
            pr = tracking.evaluate_precision(cands, t, 0.5)
            agg[name].append({**ev, "precision_0.5": pr["precision"]})
        for x in tracks:
            id_history.setdefault(x["id"], []).append(i)
            box_history.setdefault(x["id"], []).append(x["box"])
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
    jitter = {}
    for tid, boxes in box_history.items():
        if len(boxes) >= 3:
            jitter[str(tid)] = [round(max(b[k] for b in boxes) - min(b[k] for b in boxes), 1)
                                for k in range(4)]
    print(json.dumps({"frames": FRAMES, "truth_last": truth(),
                      "latency_ms_avg": round(sum(lat) / len(lat), 1),
                      "latency_ms_max": max(lat), "summary": summary,
                      "track_frames_present": {str(k): len(v) for k, v in id_history.items()},
                      "track_box_span_px": jitter},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
