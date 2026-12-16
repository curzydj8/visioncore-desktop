#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VisionCore L0 contour-line layer (foundation first, 2026-12-16).

Zhang: build from the foundation, solid before going up. First layer is
contour lines: can Ubuntu recognize the Windows VM window outline?

Pipeline (all local, frame never leaves the machine):
  gray -> Gaussian blur -> Canny edges -> contours -> approxPolyDP
  -> rectangle candidates (area / rectangularity / aspect filters, NMS)
  -> long horizontal/vertical lines (HoughLinesP) as window-edge evidence
  -> window candidates scored from rectangle + edge-line support

evaluate() scores candidates against structured ground truth (wmctrl
window boxes) with IoU, so accuracy is measured, not claimed.
Requires OpenCV (present on ai machine); fails loudly without it.
"""
import json, time
from typing import Any, Dict, List, Sequence

import cv2
import numpy as np


def _iou(a: Sequence[int], b: Sequence[int]) -> float:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def detect(path: str, min_w: int = 40, min_h: int = 30) -> Dict[str, Any]:
    t0 = time.time()
    img = cv2.imread(path)
    if img is None:
        raise FileNotFoundError(path)
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blur, 50, 150)
    edge_ratio = round(float(np.count_nonzero(edges)) / (w * h), 4)
    dilated = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
    contours, hierarchy = cv2.findContours(
        dilated, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

    rects = []
    for c in contours:
        area = cv2.contourArea(c)
        x, y, cw, ch = cv2.boundingRect(c)
        if cw < min_w or ch < min_h or area < 1500:
            continue
        rectangularity = area / float(cw * ch)
        if rectangularity < 0.55:
            continue
        approx = cv2.approxPolyDP(c, 0.02 * cv2.arcLength(c, True), True)
        rects.append({
            "box": [int(x), int(y), int(x + cw), int(y + ch)],
            "area": int(area), "rectangularity": round(float(rectangularity), 3),
            "aspect": round(cw / float(ch), 3),
            "approx_vertices": int(len(approx)),
            "is_quadrilateral": bool(len(approx) == 4),
        })
    # NMS: largest first, drop near-duplicates
    rects.sort(key=lambda r: -r["area"])
    kept: List[Dict[str, Any]] = []
    for r in rects:
        if any(_iou(r["box"], k["box"]) > 0.85 for k in kept):
            continue
        kept.append(r)

    # Long straight lines: window borders are long H/V lines.
    # Astra review 2026-12-16: lower threshold so occluded borders survive.
    lines = cv2.HoughLinesP(edges, 1, np.pi / 180, threshold=45,
                            minLineLength=50, maxLineGap=20)
    h_lines, v_lines = [], []
    if lines is not None:
        for x1, y1, x2, y2 in lines[:, 0]:
            length = float(np.hypot(x2 - x1, y2 - y1))
            if abs(y2 - y1) <= 2 and length >= 100:
                h_lines.append({"y": int(y1), "x0": int(min(x1, x2)),
                                "x1": int(max(x1, x2)), "length": int(length)})
            elif abs(x2 - x1) <= 2 and length >= 100:
                v_lines.append({"x": int(x1), "y0": int(min(y1, y2)),
                                "y1": int(max(y1, y2)), "length": int(length)})
    # Merge collinear segments (Astra): same y/x within 4px, gap <=30px.
    def _merge(lines, axis, a, b):
        merged = []
        for l in sorted(lines, key=lambda l: (l[axis], l[a])):
            if merged and abs(l[axis] - merged[-1][axis]) <= 4 \
                    and l[a] - merged[-1][b] <= 30:
                m = merged[-1]
                m[b] = max(m[b], l[b]); m[a] = min(m[a], l[a])
                m["length"] = m[b] - m[a]
            else:
                merged.append(dict(l))
        return sorted(merged, key=lambda l: -l["length"])
    h_lines = _merge(h_lines, "y", "x0", "x1")
    v_lines = _merge(v_lines, "x", "y0", "y1")

    def line_support(box):
        """Fraction of the 4 borders covered by a long line within 4px."""
        x0, y0, x1, y1 = box
        top = any(abs(l["y"] - y0) <= 4 and l["x0"] <= x0 + 20 and l["x1"] >= x1 - 20
                  for l in h_lines)
        bottom = any(abs(l["y"] - y1) <= 4 and l["x0"] <= x0 + 20 and l["x1"] >= x1 - 20
                     for l in h_lines)
        left = any(abs(l["x"] - x0) <= 4 and l["y0"] <= y0 + 20 and l["y1"] >= y1 - 20
                   for l in v_lines)
        right = any(abs(l["x"] - x1) <= 4 and l["y0"] <= y0 + 20 and l["y1"] >= y1 - 20
                    for l in v_lines)
        return sum([top, bottom, left, right]) / 4.0

    windows = []
    for r in kept:
        bw, bh = r["box"][2] - r["box"][0], r["box"][3] - r["box"][1]
        if bw >= 200 and bh >= 150 and r["rectangularity"] >= 0.6:
            support = line_support(r["box"])
            windows.append({**r, "source": "contour",
                            "border_line_support": support,
                            "score": round(0.6 * r["rectangularity"] + 0.4 * support, 3)})

    # Channel B (Astra): synthesize boxes from line pairs so a partially
    # occluded window still yields a candidate. Pair two horizontal lines
    # >=150px apart; x-extent from their overlap, snapped to vertical
    # lines or screen edges when close.
    synth = []
    hs = [l for l in h_lines if l["length"] >= 200]
    for i, top in enumerate(hs):
        for bottom in hs[i + 1:]:
            y0, y1 = sorted([top["y"], bottom["y"]])
            if y1 - y0 < 150:
                continue
            x0 = max(top["x0"], bottom["x0"])
            x1 = min(top["x1"], bottom["x1"])
            if x1 - x0 < 350:
                x0, x1 = min(top["x0"], bottom["x0"]), max(top["x1"], bottom["x1"])
            # width>=350 and landscape-ish: kills vertical-strip false boxes
            if x1 - x0 < 350 or (x1 - x0) < 0.8 * (y1 - y0):
                continue
            for vl in v_lines:
                if abs(vl["x"] - x0) <= 30:
                    x0 = vl["x"]
                if abs(vl["x"] - x1) <= 30:
                    x1 = vl["x"]
            if x0 <= 30:
                x0 = 0
            if x1 >= w - 30:
                x1 = w
            box = [int(x0), int(y0), int(x1), int(y1)]
            support = line_support(box)
            synth.append({"box": box, "source": "line_pair",
                          "area": (x1 - x0) * (y1 - y0),
                          "rectangularity": 0.0, "border_line_support": support,
                          "score": round(0.35 + 0.4 * support, 3)})
    # Fuse: score order, NMS IoU>0.7 (contour channel wins ties by score)
    fused = []
    for cand in sorted(windows + synth, key=lambda r: -r["score"]):
        if any(_iou(cand["box"], f["box"]) > 0.7 for f in fused):
            continue
        fused.append(cand)
    windows = fused[:20]

    return {"size": [w, h], "edge_ratio": edge_ratio,
            "contours_raw": len(contours), "rectangles": kept,
            "h_lines": h_lines[:50], "v_lines": v_lines[:50],
            "window_candidates": windows,
            "elapsed_s": round(time.time() - t0, 3)}


def evaluate(candidates: List[Dict[str, Any]],
             truth: List[Dict[str, Any]]) -> Dict[str, Any]:
    """truth: [{title, box:[x0,y0,x1,y1]}]; IoU match at 0.5 and 0.8."""
    rows = []
    for t in truth:
        best = max((_iou(c["box"], t["box"]) for c in candidates), default=0.0)
        rows.append({"title": t["title"], "box": t["box"],
                     "best_iou": round(best, 3),
                     "matched_0.5": best >= 0.5, "matched_0.8": best >= 0.8})
    n = len(rows) or 1
    return {"truth_count": len(rows), "candidate_count": len(candidates),
            "recall_iou0.5": round(sum(r["matched_0.5"] for r in rows) / n, 3),
            "recall_iou0.8": round(sum(r["matched_0.8"] for r in rows) / n, 3),
            "mean_best_iou": round(sum(r["best_iou"] for r in rows) / n, 3),
            "per_window": rows}


def annotate(path: str, result: Dict[str, Any], out_path: str) -> str:
    img = cv2.imread(path)
    for r in result["rectangles"]:
        x0, y0, x1, y1 = r["box"]
        cv2.rectangle(img, (x0, y0), (x1, y1), (80, 80, 255), 1)
    for l in result["h_lines"][:30]:
        cv2.line(img, (l["x0"], l["y"]), (l["x1"], l["y"]), (255, 200, 0), 1)
    for l in result["v_lines"][:30]:
        cv2.line(img, (l["x"], l["y0"]), (l["x"], l["y1"]), (255, 200, 0), 1)
    for i, wn in enumerate(result["window_candidates"][:10]):
        x0, y0, x1, y1 = wn["box"]
        cv2.rectangle(img, (x0, y0), (x1, y1), (0, 255, 0), 3)
        cv2.putText(img, f"W{i} {wn['score']}", (x0 + 4, max(14, y0 - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)
    cv2.imwrite(out_path, img)
    return out_path


if __name__ == "__main__":
    import sys
    res = detect(sys.argv[1])
    if len(sys.argv) > 2:
        annotate(sys.argv[1], res, sys.argv[2])
    summary = {k: (len(v) if isinstance(v, list) else v) for k, v in res.items()}
    summary["top_windows"] = res["window_candidates"][:5]
    print(json.dumps(summary, ensure_ascii=False, indent=1))
