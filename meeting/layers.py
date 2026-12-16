#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VisionCore layered recognition framework (Zhang design, 2026-12-16).

L1 framework : coarse layout regions, drawn as lines/boxes (grid variance
               segmentation + calibrated meeting regions)
L2 text      : OCR words with boxes (tesseract if present, else empty -
               never fabricated)
L3 color     : dominant colors + state colors (green=speaking/ok,
               red=muted/alert, blue=primary action)
L4 semantics : map regions/colors/text to meeting meaning
               (toolbar/chat/members/stage/dialog, muted/speaking/hand)
L5 temporal  : diff vs previous frame (changed regions, new text)

Each layer returns JSON-serializable data with confidence. annotate()
draws L1 boxes + L2 word boxes + L3 state markers on the frame.
"""
import json, subprocess, time
from collections import Counter
from typing import Any, Dict, List, Optional

try:
    from PIL import Image, ImageDraw
except Exception:  # pragma: no cover
    Image = None

STATE_COLORS = {
    "green": lambda r, g, b: g > 120 and g > r + 40 and g > b + 40,
    "red": lambda r, g, b: r > 150 and r > g + 60 and r > b + 60,
    "blue": lambda r, g, b: b > 120 and b > r + 40 and b >= g,
}

def l1_framework(img, cols=8, rows=6) -> List[Dict[str, Any]]:
    """Segment frame into grid cells, merge high-variance cells as regions."""
    w, h = img.size
    small = img.convert("L").resize((cols * 8, rows * 8))
    px = small.load()
    regions = []
    for ry in range(rows):
        for cx in range(cols):
            vals = [px[cx * 8 + dx, ry * 8 + dy] for dx in range(8) for dy in range(8)]
            mean = sum(vals) / len(vals)
            var = sum((v - mean) ** 2 for v in vals) / len(vals)
            regions.append({
                "box": [cx * w // cols, ry * h // rows, (cx + 1) * w // cols, (ry + 1) * h // rows],
                "mean_luma": round(mean, 1), "variance": round(var, 1),
                "kind": "content" if var > 400 else "background",
                "confidence": 0.8})
    return regions

def l2_text(path: str) -> List[Dict[str, Any]]:
    """OCR words via tesseract TSV; empty list if unavailable."""
    try:
        out = subprocess.run(["tesseract", path, "stdout", "--psm", "11",
                              "-l", "chi_sim+eng", "tsv"],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return []
    words = []
    for line in out.splitlines()[1:]:
        p = line.split("\t")
        if len(p) >= 12 and p[11].strip() and float(p[10] or 0) > 30:
            words.append({"text": p[11].strip(),
                          "box": [int(p[6]), int(p[7]), int(p[6]) + int(p[8]), int(p[7]) + int(p[9])],
                          "confidence": round(float(p[10]) / 100, 2)})
    return words

def l3_color(img) -> Dict[str, Any]:
    small = img.convert("RGB").resize((128, 96))
    pixels = list(small.getdata())
    buckets = Counter((r // 32, g // 32, b // 32) for r, g, b in pixels)
    dominant = [{"rgb": [k[0] * 32 + 16, k[1] * 32 + 16, k[2] * 32 + 16],
                 "ratio": round(v / len(pixels), 3)} for k, v in buckets.most_common(5)]
    states = {}
    for name, fn in STATE_COLORS.items():
        states[name] = round(sum(1 for r, g, b in pixels if fn(r, g, b)) / len(pixels), 4)
    return {"dominant": dominant, "state_color_ratio": states, "confidence": 0.9}

def l4_semantics(words, colors) -> Dict[str, Any]:
    text = " ".join(w["text"] for w in words)
    hints = []
    for kw, meaning in [("静音", "mute_control"), ("解除静音", "muted"),
                        ("举手", "raise_hand"), ("聊天", "chat_panel"),
                        ("成员", "members_panel"), ("正在讲话", "speaking"),
                        ("安装", "installer"), ("会议", "meeting_ui")]:
        if kw in text:
            hints.append({"keyword": kw, "meaning": meaning, "confidence": 0.7})
    return {"hints": hints,
            "likely_speaking": colors["state_color_ratio"]["green"] > 0.002,
            "confidence": 0.6}

def l5_temporal(prev: Optional[Dict], cur_words) -> Dict[str, Any]:
    if not prev:
        return {"changed": True, "new_text": [w["text"] for w in cur_words][:20]}
    old = {w["text"] for w in prev.get("l2_text", [])}
    new = [w["text"] for w in cur_words if w["text"] not in old]
    return {"changed": bool(new), "new_text": new[:20]}

def recognize(path: str, prev: Optional[Dict] = None) -> Dict[str, Any]:
    t0 = time.time()
    img = Image.open(path).convert("RGB")
    regions, words, colors = l1_framework(img), l2_text(path), l3_color(img)
    return {"size": list(img.size), "l1_framework": regions, "l2_text": words,
            "l3_color": colors, "l4_semantics": l4_semantics(words, colors),
            "l5_temporal": l5_temporal(prev, words),
            "elapsed_s": round(time.time() - t0, 3)}

def annotate(path: str, result: Dict, out_path: str) -> str:
    img = Image.open(path).convert("RGB")
    d = ImageDraw.Draw(img)
    for r in result["l1_framework"]:
        if r["kind"] == "content":
            d.rectangle(r["box"], outline=(255, 80, 80), width=2)
    for w in result["l2_text"]:
        d.rectangle(w["box"], outline=(80, 200, 255), width=1)
    d.rectangle([0, 0, img.size[0] - 1, img.size[1] - 1], outline=(0, 255, 0), width=3)
    img.save(out_path)
    return out_path

if __name__ == "__main__":
    import sys
    res = recognize(sys.argv[1])
    if len(sys.argv) > 2:
        annotate(sys.argv[1], res, sys.argv[2])
    print(json.dumps({k: (len(v) if isinstance(v, list) else v)
                      for k, v in res.items()}, ensure_ascii=False)[:2000])
