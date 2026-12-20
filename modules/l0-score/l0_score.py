"""VisionCore L0 scoring improvement, synthetic-only validation module.

This module does not claim real-frame performance; real validation on ai is
pending. Baseline real numbers for context are v1 P@0.5=0.159, R@0.5=1.0,
R@0.8=0.06, meanIoU=0.674; v2 candidate P@0.5=0.36 and tracked-confirmed
P@0.5=0.33.

The temporal edge persistence idea is related to temporal consistency and
track-before-detect approaches. Line merging and line-pair synthesis mirror
meeting/contours.py (Astra channel B). The scoring structure extends
meeting/tracking.py rescore (channel C). No external code is copied.

Integration fixes by till after Astra v1 test round (3/5 pass): nearest
right-edge snap in synth_candidates (was farthest/screen edge), aspect
guard aligned to baseline [0.5,3.2], border order top/bottom/left/right,
global-greedy evaluate, union-extent fallback for
occlusion-truncated borders + 30px snap limit in synth_candidates. Astra fix-round v2 was rejected: it rewrote the
API and imported cv2 (unavailable here, explicitly excluded).
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import random
from typing import Any, Iterable, Sequence

import numpy as np


Box = Sequence[float]


def _box(b: Box) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = map(float, b)
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def _area(b: Box) -> float:
    x0, y0, x1, y1 = _box(b)
    return max(0.0, x1 - x0) * max(0.0, y1 - y0)


def iou(a: Box, b: Box) -> float:
    ax0, ay0, ax1, ay1 = _box(a)
    bx0, by0, bx1, by1 = _box(b)
    w = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    h = max(0.0, min(ay1, by1) - max(ay0, by0))
    inter = w * h
    union = _area(a) + _area(b) - inter
    return inter / union if union else 0.0


def _overlap_fraction(a0: float, a1: float, b0: float, b1: float) -> float:
    length = max(1.0, a1 - a0)
    return max(0.0, min(a1, b1) - max(a0, b0)) / length


def _line_value(line: dict[str, Any], key: str, default: float = 0.0) -> float:
    try:
        return float(line.get(key, default))
    except (TypeError, ValueError):
        return default


def _border_coverage(
    b: Box,
    h_lines: Iterable[dict[str, Any]],
    v_lines: Iterable[dict[str, Any]],
    tol: float = 6.0,
) -> list[float]:
    x0, y0, x1, y1 = _box(b)
    out: list[float] = []
    for y in (y0, y1):
        best = 0.0
        for ln in h_lines:
            ly = _line_value(ln, "y")
            if abs(ly - y) <= tol:
                best = max(best, _overlap_fraction(x0, x1,
                                                   _line_value(ln, "x0"),
                                                   _line_value(ln, "x1")))
        out.append(min(1.0, best))
    for x in (x0, x1):  # left, right (baseline tracking.py order)
        best = 0.0
        for ln in v_lines:
            lx = _line_value(ln, "x")
            if abs(lx - x) <= tol:
                best = max(best, _overlap_fraction(y0, y1,
                                                   _line_value(ln, "y0"),
                                                   _line_value(ln, "y1")))
        out.append(min(1.0, best))
    return out


def _interior_density(
    b: Box,
    h_lines: Iterable[dict[str, Any]],
    v_lines: Iterable[dict[str, Any]],
    tol: float = 14.0,
) -> float:
    """Return a bounded penalty signal for long interior, border-parallel lines."""
    x0, y0, x1, y1 = _box(b)
    width, height = max(1.0, x1 - x0), max(1.0, y1 - y0)
    score = 0.0
    for ln in h_lines:
        y = _line_value(ln, "y")
        if y0 + tol < y < y1 - tol:
            near = min(abs(y - y0), abs(y - y1))
            if near < 0.35 * height:
                overlap = _overlap_fraction(x0, x1,
                                            _line_value(ln, "x0"),
                                            _line_value(ln, "x1"))
                score += overlap * min(1.0, _line_value(ln, "length") / width)
    for ln in v_lines:
        x = _line_value(ln, "x")
        if x0 + tol < x < x1 - tol:
            near = min(abs(x - x0), abs(x - x1))
            if near < 0.35 * width:
                overlap = _overlap_fraction(y0, y1,
                                            _line_value(ln, "y0"),
                                            _line_value(ln, "y1"))
                score += overlap * min(1.0, _line_value(ln, "length") / height)
    return min(1.0, score / 2.0)


class EdgeHistory:
    """A short, decay-weighted history of merged horizontal and vertical lines."""

    def __init__(self, window: int = 8, decay: float = 0.85, tol: float = 6.0):
        self.window = max(1, int(window))
        self.decay = float(decay)
        self.tol = float(tol)
        self.frames: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []

    def add_frame(self, h_lines: Iterable[dict[str, Any]],
                  v_lines: Iterable[dict[str, Any]]) -> None:
        self.frames.append((list(h_lines), list(v_lines)))
        if len(self.frames) > self.window:
            del self.frames[:-self.window]

    def historical_support(self, box: Box) -> dict[str, list[float]]:
        if not self.frames:
            return {"hist_coverage": [0.0] * 4, "persistence": [0.0] * 4}
        values: list[list[float]] = []
        for hs, vs in self.frames:
            values.append(_border_coverage(box, hs, vs, self.tol))
        weights = [self.decay ** (len(values) - 1 - i)
                   for i in range(len(values))]
        denom = sum(weights) or 1.0
        coverage = [
            sum(row[k] * weights[i] for i, row in enumerate(values)) / denom
            for k in range(4)
        ]
        persistence = [
            sum(row[k] >= 0.5 for row in values) / len(values)
            for k in range(4)
        ]
        return {"hist_coverage": coverage, "persistence": persistence}

    def __len__(self) -> int:
        return len(self.frames)


def _candidate_score(
    c: dict[str, Any],
    current: list[float],
    hist: list[float],
    persistence: list[float],
    density: float,
    confirmed_boxes: Sequence[Box],
    history_len: int,
) -> tuple[float, str]:
    strong = sum(v >= 0.5 for v in current)
    hstrong = sum(v >= 0.5 for v in hist)
    pstrong = sum(v >= 0.5 for v in persistence)
    current_mean = float(np.mean(current))
    hist_mean = float(np.mean(hist))
    persist_mean = float(np.mean(persistence))
    source = c.get("source", "unknown")
    rectangularity = float(c.get("rectangularity", 0.75))
    prior = 0.05 if source == "line_pair" else 0.0
    geometry = min(1.0, max(0.0, rectangularity))
    track = max((iou(c["box"], b) for b in confirmed_boxes), default=0.0)
    score = (
        0.42 * current_mean
        + 0.27 * hist_mean
        + 0.16 * persist_mean
        + 0.08 * geometry
        + prior
        + 0.12 * track
        - 0.16 * density
    )
    score = max(0.0, min(1.0, score))
    reason = "current-border evidence"
    if hstrong >= 2 and pstrong >= 2 and current_mean < 0.5:
        score = min(1.0, score + 0.20)
        reason = "historical persistent border support"
    elif track > 0.5:
        reason = "track-matched border evidence"
    elif density > 0.45:
        reason = "interior-line penalty"
    return score, reason


def rescore_v3(
    candidates: Iterable[dict[str, Any]],
    h_lines: Iterable[dict[str, Any]],
    v_lines: Iterable[dict[str, Any]],
    size: tuple[int, int],
    history: EdgeHistory | None = None,
    confirmed_boxes: Iterable[Box] = (),
) -> list[dict[str, Any]]:
    """Score, reject, and NMS candidates using current and temporal edges."""
    hs, vs = list(h_lines), list(v_lines)
    confirmed = list(confirmed_boxes)
    hist_len = len(history) if history is not None else 0
    output: list[dict[str, Any]] = []
    width, height = size
    for original in candidates:
        c = dict(original)
        b = _box(c["box"])
        x0, y0, x1, y1 = b
        if x1 <= x0 or y1 <= y0 or x0 >= width or y0 >= height:
            continue
        current = _border_coverage(b, hs, vs)
        support = (history.historical_support(b) if history is not None
                   else {"hist_coverage": [0.0] * 4, "persistence": [0.0] * 4})
        hist = support["hist_coverage"]
        persistence = support["persistence"]
        density = _interior_density(b, hs, vs)
        score, reason = _candidate_score(
            c, current, hist, persistence, density, confirmed, hist_len
        )
        track = max((iou(b, x) for x in confirmed), default=0.0)
        no_history_spurious = (
            hist_len >= 3 and np.mean(hist) < 0.12 and track < 0.35
            and np.mean(current) >= 0.55
        )
        weak = score < 0.30
        # A mature history rejects a one-frame current-only object. Cold start
        # intentionally retains ordinary current evidence.
        if no_history_spurious:
            continue
        if weak and not (hist_len >= 2 and np.mean(hist) >= 0.45):
            continue
        c.update({
            "box": list(b),
            "border_coverage": current,
            "hist_coverage": hist,
            "persistence": persistence,
            "strong_borders": sum(x >= 0.5 for x in current),
            "interior_density": density,
            "score_v3": score,
            "kept_reason": reason,
        })
        output.append(c)
    output.sort(key=lambda x: x["score_v3"], reverse=True)
    kept: list[dict[str, Any]] = []
    for c in output:
        if all(iou(c["box"], k["box"]) <= 0.6 for k in kept):
            kept.append(c)
        if len(kept) >= 12:
            break
    # Containment suppression (till integration): a merged mega-box whose
    # borders are borrowed from >=2 stronger inner windows is a synthesis
    # artefact, not a window. Require 2 inners so a real back window
    # containing one front window survives.
    def _contains(outer, inner):
        ox0, oy0, ox1, oy1 = outer; ix0, iy0, ix1, iy1 = inner
        inter = max(0.0, min(ox1, ix1) - max(ox0, ix0)) * \
            max(0.0, min(oy1, iy1) - max(oy0, iy0))
        return inter >= 0.9 * max(1.0, (ix1 - ix0) * (iy1 - iy0))
    return [c for c in kept if sum(
        1 for k in kept if k is not c
        and k["score_v3"] >= c["score_v3"]
        and _contains(c["box"], k["box"])) < 2]


def make_frame(
    size: tuple[int, int],
    windows: Sequence[Box],
    occluders: Iterable[Box] = (),
    clutter: Iterable[Any] = (),
    seed: int = 0,
) -> np.ndarray:
    """Create a deterministic grayscale desktop-like frame for synthetic tests."""
    width, height = size
    frame = np.full((height, width), 40, dtype=np.uint8)
    rng = random.Random(seed)

    def rect(box: Box, value: int, border: int = 0) -> None:
        x0, y0, x1, y1 = [int(round(v)) for v in _box(box)]
        x0, x1 = max(0, x0), min(width - 1, x1)
        y0, y1 = max(0, y0), min(height - 1, y1)
        if x1 <= x0 or y1 <= y0:
            return
        frame[y0:y1 + 1, x0:x1 + 1] = value
        if border:
            frame[y0:y0 + border, x0:x1 + 1] = 245
            frame[y1 - border + 1:y1 + 1, x0:x1 + 1] = 245
            frame[y0:y1 + 1, x0:x0 + border] = 245
            frame[y0:y1 + 1, x1 - border + 1:x1 + 1] = 245

    for i, b in enumerate(windows):
        rect(b, 105 + (i * 35) % 90, 2)
        x0, y0, x1, _ = [int(v) for v in _box(b)]
        frame[max(0, y0 + 4):min(height, y0 + 24),
              max(0, x0 + 2):min(width, x1 - 1)] = 180
    for b in occluders:
        rect(b, 40, 0)
    for item in clutter:
        if isinstance(item, (tuple, list)) and len(item) == 4:
            x0, y0, x1, y1 = map(int, item)
            if y0 == y1:
                frame[max(0, y0 - 1):min(height, y0 + 2),
                      max(0, x0):min(width, x1)] = 220
            else:
                frame[max(0, y0 - 1):min(height, y0 + 2),
                      max(0, x0):min(width, x1)] = 150
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            b, count = item
            x0, y0, x1, y1 = map(int, _box(b))
            for _ in range(int(count)):
                y = rng.randint(y0 + 5, max(y0 + 5, y1 - 5))
                x = rng.randint(x0 + 5, max(x0 + 5, x1 - 30))
                length = rng.randint(10, min(80, max(10, x1 - x)))
                frame[y:y + 2, x:min(width, x + length)] = 150
    return frame


def _runs(bits: np.ndarray, minimum: int) -> list[tuple[int, int]]:
    padded = np.r_[False, bits, False]
    starts = np.flatnonzero(padded[1:] & ~padded[:-1])
    ends = np.flatnonzero(~padded[1:] & padded[:-1])
    return [(int(a), int(b - 1)) for a, b in zip(starts, ends)
            if b - a >= minimum]


def _merge_segments(items: list[tuple[int, int, int]], axis_limit: int,
                    gap: int = 30) -> list[dict[str, int]]:
    if not items:
        return []
    items.sort()
    groups: list[list[tuple[int, int, int]]] = []
    for item in items:
        if not groups:
            groups.append([item])
            continue
        group = groups[-1]
        _, a0, a1 = item
        _, _, last_a1 = group[-1]
        if item[0] - group[-1][0] <= 4 and a0 <= last_a1 + gap:
            group.append(item)
        else:
            groups.append([item])
    result = []
    for group in groups:
        axis = int(round(np.mean([x[0] for x in group])))
        a0 = max(0, min(x[1] for x in group))
        a1 = min(axis_limit - 1, max(x[2] for x in group))
        result.append({"axis": axis, "a0": a0, "a1": a1,
                       "length": max(0, a1 - a0)})
    return result


def extract_lines(frame: np.ndarray, min_len: int = 100) -> tuple[list[dict[str, int]], list[dict[str, int]]]:
    """Extract long horizontal and vertical gradient runs without OpenCV."""
    a = np.asarray(frame, dtype=np.int16)
    gx = np.abs(np.diff(a, axis=1, prepend=a[:, :1]))
    gy = np.abs(np.diff(a, axis=0, prepend=a[:1, :]))
    edge = np.maximum(gx, gy) >= 35
    h_items: list[tuple[int, int, int]] = []
    for y in range(edge.shape[0]):
        for x0, x1 in _runs(edge[y], min_len):
            h_items.append((y, x0, x1))
    v_items: list[tuple[int, int, int]] = []
    for x in range(edge.shape[1]):
        for y0, y1 in _runs(edge[:, x], min_len):
            v_items.append((x, y0, y1))
    hm = _merge_segments(h_items, edge.shape[1])
    vm = _merge_segments(v_items, edge.shape[0])
    hs = [{"y": x["axis"], "x0": x["a0"], "x1": x["a1"],
           "length": x["length"]} for x in hm]
    vs = [{"x": x["axis"], "y0": x["a0"], "y1": x["a1"],
           "length": x["length"]} for x in vm]
    return hs, vs


def synth_candidates(
    h_lines: Iterable[dict[str, Any]],
    v_lines: Iterable[dict[str, Any]],
    size: tuple[int, int],
) -> list[dict[str, Any]]:
    """Synthesize wide line-pair rectangles, including exact line quadruples."""
    hs, vs = list(h_lines), list(v_lines)
    width, height = size
    result: list[dict[str, Any]] = []
    for top in hs:
        for bottom in hs:
            y0, y1 = sorted((_line_value(top, "y"), _line_value(bottom, "y")))
            if y1 - y0 < 150:
                continue
            overlap0 = max(_line_value(top, "x0"), _line_value(bottom, "x0"))
            overlap1 = min(_line_value(top, "x1"), _line_value(bottom, "x1"))
            if overlap1 - overlap0 < 350:
                # Occluded border truncated: fall back to union extent
                # (mirrors contours.py channel B), width checked below.
                overlap0 = min(_line_value(top, "x0"), _line_value(bottom, "x0"))
                overlap1 = max(_line_value(top, "x1"), _line_value(bottom, "x1"))
            if overlap1 - overlap0 < 350:
                continue
            lefts = [0.0] + [_line_value(v, "x") for v in vs
                             if _line_value(v, "y0") <= y0 + 10
                             and _line_value(v, "y1") >= y1 - 10]
            rights = [float(width)] + [_line_value(v, "x") for v in vs
                                      if _line_value(v, "y0") <= y0 + 10
                                      and _line_value(v, "y1") >= y1 - 10]
            # Snap only within 30px (contours.py rule); a far spanning
            # vertical (e.g. screen edge) must not stretch the box.
            cand_l = min(lefts, key=lambda x: abs(x - overlap0))
            cand_r = min(rights, key=lambda x: abs(x - overlap1))
            x0 = cand_l if abs(cand_l - overlap0) <= 30 else overlap0
            x1 = cand_r if abs(cand_r - overlap1) <= 30 else overlap1
            if x1 - x0 < 350:
                x0, x1 = overlap0, overlap1
            if x1 - x0 < 350:
                continue
            aspect = (x1 - x0) / max(1.0, y1 - y0)
            if not 0.5 <= aspect <= 3.2:
                continue
            result.append({"box": [x0, y0, x1, y1], "source": "line_pair",
                           "score": 0.5, "rectangularity": 0.9})
    unique: list[dict[str, Any]] = []
    for c in result:
        if all(iou(c["box"], x["box"]) < 0.92 for x in unique):
            unique.append(c)
    return unique


def run_scenario(frames_spec: Sequence[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Run synthetic frame specifications through extraction, history, and scoring."""
    history = EdgeHistory()
    output = []
    for i, spec in enumerate(frames_spec):
        size = tuple(spec["size"])
        frame = spec.get("frame")
        if frame is None:
            frame = make_frame(size, spec.get("windows", ()),
                               spec.get("occluders", ()),
                               spec.get("clutter", ()), spec.get("seed", i))
        hs, vs = extract_lines(frame, spec.get("min_len", 100))
        candidates = spec.get("candidates", synth_candidates(hs, vs, size))
        output.append(rescore_v3(candidates, hs, vs, size, history,
                                 spec.get("confirmed_boxes", ())))
        history.add_frame(hs, vs)
    return output


def evaluate(candidates: Iterable[Any], truth_boxes: Sequence[Box]) -> dict[str, float]:
    """Greedy one-to-one precision, recall, and mean IoU at two thresholds."""
    if candidates and isinstance(next(iter(candidates)), dict):
        preds = [x["box"] for x in candidates]
    else:
        preds = list(candidates)
    result: dict[str, float] = {}
    for threshold in (0.5, 0.8):
        # Global greedy one-to-one (same semantics as tracking.evaluate_precision)
        ranked = sorted(
            ((iou(pred, truth), i, j)
             for i, pred in enumerate(preds)
             for j, truth in enumerate(truth_boxes)
             if iou(pred, truth) >= threshold), reverse=True)
        pairs: list[float] = []
        used_p: set[int] = set(); used_t: set[int] = set()
        for v, i, j in ranked:
            if i in used_p or j in used_t:
                continue
            used_p.add(i); used_t.add(j); pairs.append(v)
        tp = len(pairs)
        result[f"precision@{threshold}"] = tp / len(preds) if preds else 0.0
        result[f"recall@{threshold}"] = tp / len(truth_boxes) if truth_boxes else 1.0
        result[f"mean_iou@{threshold}"] = float(np.mean(pairs)) if pairs else 0.0
    return result


if __name__ == "__main__":
    print("Synthetic-only smoke test; real validation on ai is pending.")
    size = (1024, 768)
    truth = [[80, 100, 500, 430], [560, 180, 980, 650]]
    spec = [{"size": size, "windows": truth, "seed": 7}]
    result = run_scenario(spec)[0]
    print(evaluate(result, truth), "candidates=", len(result))
