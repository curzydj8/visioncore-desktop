#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VisionCore local middle layer (Zhang design, 2026-12-16).

Problem solved: screenshot round-trips to the agent are minutes-slow.
This daemon runs ON the target machine:
  - reads frames locally (scrot -> /dev/shm, ~100ms, never transferred)
  - layered recognition locally (layers.py L1-L5)
  - diffs frames locally; only incremental JSON events leave the machine
    (SSE /events, a few hundred bytes per change)
  - actions execute locally (POST /act click/type/key/chat/speak via
    xdotool + meeting-agent :8769), agent sends intent, not pixels
  - structured sources first: till-core :8765 /windows /elements,
    meeting-agent :8769 /status /recognize, voice-agent :8767 /health
OCR runs only on changed regions, never full-screen per frame.
"""
import json, os, subprocess, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections import deque

import layers
try:
    import contours
except Exception:
    contours = None
try:
    import tracking
    TRACKER = tracking.Tracker()
except Exception:
    tracking = None
    TRACKER = None

EVENTS = deque(maxlen=500)
SUBS = []
LOCK = threading.Lock()
STATE = {"frame_seq": 0, "fps": 0.0, "last_change": None, "windows": [],
         "meeting": {}, "started": time.time()}

def emit(kind, data):
    ev = {"seq": len(EVENTS) + 1, "ts": time.time(), "kind": kind, "data": data}
    with LOCK:
        EVENTS.append(ev)
        for q in list(SUBS):
            q.append(ev)
    return ev

def _get(url, timeout=2):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None

def frame_loop(interval=0.2):
    """Local frame diff: 5fps capture, emit only changed grid regions."""
    prev_sig = None
    while True:
        t0 = time.time()
        try:
            subprocess.run(["scrot", "/dev/shm/vc-frame.png"],
                           env={**os.environ, "DISPLAY": ":0"},
                           capture_output=True, timeout=5)
            from PIL import Image
            img = Image.open("/dev/shm/vc-frame.png").convert("L").resize((64, 48))
            px = list(img.getdata())
            sig = [sum(px[i:i+64]) // 64 for i in range(0, len(px), 64)]
            STATE["frame_seq"] += 1
            if prev_sig is not None:
                changed = [i for i, (a, b) in enumerate(zip(sig, prev_sig)) if abs(a - b) > 8]
                if changed:
                    STATE["last_change"] = time.time()
                    emit("frame_diff", {"rows_changed": changed[:20],
                                        "ratio": round(len(changed) / len(sig), 3)})
            prev_sig = sig
        except Exception as e:
            emit("error", {"where": "frame_loop", "err": str(e)[:200]})
        dt = time.time() - t0
        STATE["fps"] = round(1.0 / max(dt, interval), 1)
        time.sleep(max(0, interval - dt))

def state_loop(interval=2.0):
    last = {}
    while True:
        cur = {"windows": (_get("http://127.0.0.1:8765/windows") or {}),
               "meeting": _get("http://127.0.0.1:8769/status") or {},
               "voice": _get("http://127.0.0.1:8767/health") or {}}
        for k, v in cur.items():
            if json.dumps(v, sort_keys=True, default=str) != json.dumps(last.get(k), sort_keys=True, default=str):
                emit("state", {k: v})
                STATE[k if k in STATE else "meeting"] = v
        last = cur
        time.sleep(interval)

def act(action):
    """Local action execution; returns result, no pixels leave."""
    kind = action.get("kind")
    env = {**os.environ, "DISPLAY": ":0"}
    if kind == "click":
        subprocess.run(["xdotool", "mousemove", str(action["x"]), str(action["y"]), "click", "1"],
                       env=env, capture_output=True, timeout=5)
        return {"ok": True, "kind": kind}
    if kind == "key":
        subprocess.run(["xdotool", "key", action["key"]], env=env, capture_output=True, timeout=5)
        return {"ok": True, "kind": kind}
    if kind in ("chat", "speak", "reply"):
        body = json.dumps(action.get("params", {})).encode()
        req = urllib.request.Request(f"http://127.0.0.1:8769/{kind}", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return {"ok": True, "kind": kind, "result": json.loads(r.read() or b"{}")}
    if kind == "recognize":
        subprocess.run(["scrot", "/dev/shm/vc-frame.png"], env=env, capture_output=True, timeout=5)
        return {"ok": True, "kind": kind,
                "result": layers.recognize("/dev/shm/vc-frame.png")}
    return {"ok": False, "error": f"unknown kind {kind}"}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False, default=str).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/health":
            self._json({"ok": True, **STATE, "events": len(EVENTS)})
        elif self.path == "/events":
            q = deque(); SUBS.append(q)
            self.send_response(200); self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                while True:
                    while q:
                        self.wfile.write(f"data: {json.dumps(q.popleft(), ensure_ascii=False, default=str)}\n\n".encode())
                        self.wfile.flush()
                    time.sleep(0.1)
            except Exception:
                SUBS.remove(q)
        elif self.path == "/contours":
            if contours is None:
                self._json({"ok": False, "error": "opencv unavailable"}, 503)
            else:
                env = {**os.environ, "DISPLAY": ":0"}
                subprocess.run(["scrot", "-o", "/dev/shm/vc-frame.png"],
                               env=env, capture_output=True, timeout=5)
                res = contours.detect("/dev/shm/vc-frame.png")
                res["rectangles"] = res["rectangles"][:30]
                # Channel C (additive, 2.5.0 fields unchanged for A/B):
                # rescored candidates + cross-frame tracked windows.
                if tracking is not None and TRACKER is not None:
                    tight = tracking.rescore(
                        res["window_candidates"], res["h_lines"],
                        res["v_lines"], res["size"],
                        TRACKER.confirmed_boxes())
                    res["window_candidates_v2"] = tight
                    res["tracked_windows"] = TRACKER.update(tight)
                    res["tracker_frame"] = TRACKER.frame
                self._json({"ok": True, **res})
        elif self.path == "/recent":
            self._json({"events": list(EVENTS)[-50:]})
        else:
            self._json({"error": "not found"}, 404)
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        action = json.loads(self.rfile.read(n) or b"{}")
        t0 = time.time()
        try:
            r = act(action); r["elapsed_s"] = round(time.time() - t0, 3)
            emit("action", {"action": action, "result": r})
            self._json(r)
        except Exception as e:
            self._json({"ok": False, "error": str(e)[:300]}, 500)

if __name__ == "__main__":
    threading.Thread(target=frame_loop, daemon=True).start()
    threading.Thread(target=state_loop, daemon=True).start()
    emit("started", {"port": 8770})
    ThreadingHTTPServer(("127.0.0.1", 8770), H).serve_forever()
