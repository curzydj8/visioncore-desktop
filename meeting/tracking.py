#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VisionCore L0 channel C: history-box tracking + score tightening.

Prepared 2026-12-16 night (2.5.0 follow-up). Pure Python (no OpenCV),
so it is unit-testable anywhere; contours.detect() supplies candidates
plus merged h/v lines.

Design (Astra channel-C idea from astra-contours.md: history BBox with
local edge verification; this round's Astra consult was egress-blocked,
see TRACKING-20261216.md):
  - rescore(): continuous border coverage (not boolean), geometry priors,
    overlap bonus vs confirmed tracks. Line-pair boxes with <2 supported
    borders are dropped unless they match a confirmed track (occlusion
    recall is kept through the track, not through weak single frames).
  - Tracker: greedy IoU association, confirm after 2 hits, tolerate
    5 misses (1s at 5fps) with score decay, EMA box smoothing for
    confirmed tracks to cut jitter. IDs are stable while associated.
  - evaluate_precision(): one-to-one greedy matching, TP = IoU>=thr.
"""
from typing import Any, Dict, List, Sequence


def iou(a: Sequence[float], b: Sequence[float]) -> float:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def border_coverage(box, h_lines, v_lines, tol=4):
    """Per-border covered fraction in [0,1] from merged long lines."""
    x0, y0, x1, y1 = box
    w, h = max(1, x1 - x0), max(1, y1 - y0)

    def cov_h(y):
        best = 0.0
        for l in h_lines:
            if abs(l["y"] - y) <= tol:
                ov = max(0, min(l["x1"], x1) - max(l["x0"], x0))
                best = max(best, ov / w)
        return best

    def cov_v(x):
        best = 0.0
        for l in v_lines:
            if abs(l["x"] - x) <= tol:
                ov = max(0, min(l["y1"], y1) - max(l["y0"], y0))
                best = max(best, ov / h)
        return best

    return [cov_h(y0), cov_h(y1), cov_v(x0), cov_v(x1)]  # top,bottom,left,right


def rescore(candidates, h_lines, v_lines, size, confirmed_boxes=()):
    """Return tightened candidates (new list, sorted by score desc).

    score = 0.45*mean_coverage + 0.20*min_coverage_of_best3
          + 0.20*source_prior + 0.15*geometry_prior + track_bonus
    Drop rules (precision): coverage borders>=0.5 count <2 and no track
    match; area >92% of screen (full-frame false box) unless track match;
    aspect outside [0.5, 3.2].
    """
    W, H = size
    out = []
    for c in candidates:
        box = c["box"]
        bw, bh = box[2] - box[0], box[3] - box[1]
        if bw <= 0 or bh <= 0:
            continue
        aspect = bw / bh
        cov = border_coverage(box, h_lines, v_lines)
        strong = sum(1 for v in cov if v >= 0.5)
        track_iou = max((iou(box, t) for t in confirmed_boxes), default=0.0)
        if aspect < 0.5 or aspect > 3.2:
            continue
        if strong < 2 and track_iou < 0.5:
            continue
        if bw * bh > 0.92 * W * H and track_iou < 0.5:
            continue
        best3 = sorted(cov, reverse=True)[:3]
        source_prior = 1.0 if c.get("source") == "contour" else 0.55
        # geometry: prefer window-sized, mildly landscape boxes
        area_frac = (bw * bh) / float(W * H)
        geom = 1.0 if 0.08 <= area_frac <= 0.9 else 0.4
        if aspect < 0.8:
            geom *= 0.6
        score = (0.45 * (sum(cov) / 4.0) + 0.20 * (sum(best3) / 3.0)
                 + 0.20 * source_prior * c.get("rectangularity", 0.6 if source_prior == 1 else 0.6)
                 + 0.15 * geom + (0.15 if track_iou >= 0.5 else 0.0))
        out.append({**c, "border_coverage": [round(v, 3) for v in cov],
                    "strong_borders": strong, "track_iou": round(track_iou, 3),
                    "score_v2": round(min(score, 1.0), 3)})
    out.sort(key=lambda r: -r["score_v2"])
    # NMS tighter than 2.5.0 (0.7 -> 0.6): near-duplicate synth boxes
    kept = []
    for c in out:
        if any(iou(c["box"], k["box"]) > 0.6 for k in kept):
            continue
        kept.append(c)
    return kept[:12]


class Tracker:
    """Greedy IoU tracker with confirmation, miss tolerance, EMA smoothing."""

    def __init__(self, confirm_hits=2, max_misses=5, assoc_iou=0.3, ema=0.5):
        self.confirm_hits = confirm_hits
        self.max_misses = max_misses
        self.assoc_iou = assoc_iou
        self.ema = ema
        self.tracks: List[Dict[str, Any]] = []
        self._next_id = 1
        self.frame = 0

    def confirmed_boxes(self):
        return [t["box"] for t in self.tracks if t["state"] == "confirmed"]

    def update(self, candidates):
        self.frame += 1
        pairs = []
        for ti, t in enumerate(self.tracks):
            for ci, c in enumerate(candidates):
                v = iou(t["box"], c["box"])
                if v >= self.assoc_iou:
                    pairs.append((v, ti, ci))
        pairs.sort(reverse=True)
        used_t, used_c, match = set(), set(), {}
        for v, ti, ci in pairs:
            if ti in used_t or ci in used_c:
                continue
            used_t.add(ti); used_c.add(ci); match[ti] = ci
        for ti, t in enumerate(self.tracks):
            if ti in match:
                c = candidates[match[ti]]
                raw = [float(v) for v in c["box"]]
                if t["state"] == "confirmed":
                    a = self.ema
                    t["box"] = [round(a * r + (1 - a) * o, 1)
                                for r, o in zip(raw, t["box"])]
                else:
                    t["box"] = raw
                t["hits"] += 1
                t["misses"] = 0
                t["score"] = c.get("score_v2", c.get("score", 0.0))
                t["source"] = c.get("source")
                if t["hits"] >= self.confirm_hits:
                    t["state"] = "confirmed"
            else:
                t["misses"] += 1
                t["score"] = round(t["score"] * 0.8, 3)  # decay, not vanish
        self.tracks = [t for t in self.tracks if t["misses"] <= self.max_misses]
        for ci, c in enumerate(candidates):
            if ci not in used_c:
                self.tracks.append({
                    "id": self._next_id, "box": [float(v) for v in c["box"]],
                    "score": c.get("score_v2", c.get("score", 0.0)),
                    "source": c.get("source"), "hits": 1, "misses": 0,
                    "state": "tentative", "born_frame": self.frame})
                self._next_id += 1
        return [dict(t) for t in sorted(
            self.tracks, key=lambda t: (t["state"] != "confirmed", -t["score"]))]


def evaluate_precision(candidates, truth, thr=0.5):
    """One-to-one greedy matching. Returns precision/recall/mean IoU."""
    pairs = []
    for ci, c in enumerate(candidates):
        for ti, t in enumerate(truth):
            v = iou(c["box"], t["box"])
            if v >= thr:
                pairs.append((v, ci, ti))
    pairs.sort(reverse=True)
    used_c, used_t, ious = set(), set(), []
    for v, ci, ti in pairs:
        if ci in used_c or ti in used_t:
            continue
        used_c.add(ci); used_t.add(ti); ious.append(v)
    nc, nt = len(candidates), len(truth)
    return {"candidate_count": nc, "truth_count": nt, "tp": len(ious),
            "precision": round(len(ious) / nc, 3) if nc else 0.0,
            "recall": round(len(ious) / nt, 3) if nt else 0.0,
            "mean_matched_iou": round(sum(ious) / len(ious), 3) if ious else 0.0}
