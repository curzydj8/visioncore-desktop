#!/usr/bin/env python3
"""VisionCore till-core MVP: desktop perception REST API for till.

Stdlib only. Real data sources:
- windows: wmctrl -lG + xdotool (active window)
- OCR: scrot screenshot + tesseract (chi_sim+eng, TSV word confidence)
- elements: AT-SPI via pyatspi (honest degradation if unavailable)
Binds 0.0.0.0:8765 so till can reach it over Tailscale.
"""
import csv
import io
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

os.environ.setdefault("DISPLAY", ":0")
os.environ.setdefault("XAUTHORITY", os.path.expanduser("~/.Xauthority"))

PORT = int(os.environ.get("VISIONCORE_PORT", "8765"))
START = time.time()


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def run(cmd, timeout=30):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def get_windows():
    r = run(["wmctrl", "-lG"], timeout=10)
    windows = []
    for line in r.stdout.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        wid, desktop, x, y, w, h, host, title = parts
        windows.append({
            "id": wid, "desktop": int(desktop),
            "x": int(x), "y": int(y), "width": int(w), "height": int(h),
            "host": host, "title": title,
        })
    active = None
    try:
        a = run(["xdotool", "getactivewindow"], timeout=5)
        if a.returncode == 0 and a.stdout.strip():
            active = hex(int(a.stdout.strip()))
            for win in windows:
                win["active"] = int(win["id"], 16) == int(active, 16)
    except Exception:
        pass
    return {"active_window_id": active, "count": len(windows), "windows": windows}


def screenshot_png():
    fd, path = tempfile.mkstemp(suffix=".png", prefix="visioncore-")
    os.close(fd)
    try:
        r = run(["scrot", "-o", path], timeout=15)
        if r.returncode != 0:
            raise RuntimeError(f"scrot failed: {r.stderr.strip()}")
        with open(path, "rb") as f:
            return f.read()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def ocr_screen():
    png = screenshot_png()
    fd, path = tempfile.mkstemp(suffix=".png", prefix="visioncore-ocr-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(png)
        scale = 1
        try:
            from PIL import Image
            img = Image.open(path).convert("L")
            scale = 2
            img.resize((img.width * scale, img.height * scale)).save(path)
        except Exception:
            scale = 1
        r = run(["tesseract", path, "stdout", "-l", "chi_sim+eng", "tsv"], timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"tesseract failed: {r.stderr.strip()}")
        words, lines = [], {}
        reader = csv.DictReader(io.StringIO(r.stdout), delimiter="\t", quoting=csv.QUOTE_NONE)
        for row in reader:
            text = (row.get("text") or "").strip()
            try:
                conf = float(row.get("conf", -1))
            except ValueError:
                conf = -1
            if not text or conf < 0:
                continue
            word = {
                "text": text, "confidence": round(conf / 100.0, 3),
                "x": int(row["left"]) // scale, "y": int(row["top"]) // scale,
                "width": int(row["width"]) // scale, "height": int(row["height"]) // scale,
            }
            words.append(word)
            key = (row["block_num"], row["par_num"], row["line_num"])
            lines.setdefault(key, []).append(text)
        text = "\n".join(" ".join(v) for v in lines.values())
        mean_conf = round(sum(w["confidence"] for w in words) / len(words), 3) if words else 0.0
        return {
            "text": text, "words": words, "word_count": len(words),
            "mean_confidence": mean_conf, "languages": ["chi_sim", "eng"],
            "engine": "tesseract",
        }
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def get_elements(max_elements=800, max_depth=6):
    try:
        import pyatspi
    except Exception as e:
        return {"available": False, "reason": f"pyatspi import failed: {e}", "elements": []}
    elements = []
    try:
        desktop = pyatspi.Registry.getDesktop(0)
    except Exception as e:
        return {"available": False, "reason": f"AT-SPI desktop unavailable: {e}", "elements": []}

    def walk(node, app_name, depth, path):
        if len(elements) >= max_elements or depth > max_depth:
            return
        try:
            role = node.getRoleName()
            name = node.name or ""
        except Exception:
            return
        bbox = None
        try:
            ext = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
            if ext.width > 0 and ext.height > 0 and -10000 < ext.x < 100000 and -10000 < ext.y < 100000:
                bbox = {"x": ext.x, "y": ext.y, "width": ext.width, "height": ext.height}
        except Exception:
            pass
        # Keep named or interactive-ish nodes; skip anonymous containers beyond app level
        if name or depth <= 1 or role in ("push button", "text", "entry", "check box",
                                          "radio button", "menu item", "link", "combo box"):
            elements.append({
                "app": app_name, "role": role, "name": name,
                "bbox": bbox, "depth": depth, "path": path,
            })
        try:
            count = min(node.childCount, 60)
        except Exception:
            return
        for i in range(count):
            try:
                child = node.getChildAtIndex(i)
            except Exception:
                continue
            if child is not None:
                walk(child, app_name, depth + 1, f"{path}/{i}")
            if len(elements) >= max_elements:
                return

    apps = []
    for i in range(desktop.childCount):
        try:
            app = desktop.getChildAtIndex(i)
            app_name = app.name or f"app-{i}"
        except Exception:
            continue
        apps.append(app_name)
        walk(app, app_name, 0, str(i))
        if len(elements) >= max_elements:
            break
    return {
        "available": True, "source": "at-spi/pyatspi",
        "applications": apps, "count": len(elements),
        "truncated": len(elements) >= max_elements,
        "elements": elements,
    }


def capabilities():
    caps = {}
    for name, cmd in [("wmctrl", ["wmctrl", "--version"]),
                      ("xdotool", ["xdotool", "--version"]),
                      ("scrot", ["scrot", "--version"]),
                      ("tesseract", ["tesseract", "--version"])]:
        try:
            r = run(cmd, timeout=5)
            caps[name] = (r.stdout or r.stderr).splitlines()[0].strip() if (r.stdout or r.stderr) else "ok"
        except Exception as e:
            caps[name] = f"unavailable: {e}"
    try:
        import pyatspi  # noqa
        caps["pyatspi"] = "available"
    except Exception as e:
        caps["pyatspi"] = f"unavailable: {e}"
    return caps


class Handler(BaseHTTPRequestHandler):
    server_version = "VisionCoreTillCore/0.1"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)
        try:
            if path in ("/", "/health"):
                self.send_json({
                    "service": "visioncore-till-core", "version": "0.1.0",
                    "status": "ok", "timestamp": now_iso(),
                    "uptime_seconds": round(time.time() - START, 1),
                    "display": os.environ.get("DISPLAY"),
                    "capabilities": capabilities(),
                    "endpoints": ["/health", "/windows", "/screen/text",
                                  "/elements", "/snapshot", "/screen.png"],
                })
            elif path == "/windows":
                self.send_json({"timestamp": now_iso(), **get_windows()})
            elif path == "/screen/text":
                self.send_json({"timestamp": now_iso(), **ocr_screen()})
            elif path == "/elements":
                max_el = int(qs.get("max", ["800"])[0])
                self.send_json({"timestamp": now_iso(), **get_elements(max_elements=max_el)})
            elif path == "/snapshot":
                snap = {"timestamp": now_iso(), "source": "visioncore-till-core"}
                snap["windows"] = get_windows()
                snap["ocr"] = ocr_screen()
                snap["elements"] = get_elements()
                snap["confidence"] = {
                    "ocr_mean": snap["ocr"]["mean_confidence"],
                    "elements_available": snap["elements"]["available"],
                    "window_count": snap["windows"]["count"],
                }
                self.send_json(snap)
            elif path == "/screen.png":
                png = screenshot_png()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                self.wfile.write(png)
            else:
                self.send_json({"error": "not found", "path": path}, code=404)
        except Exception as e:
            self.send_json({"error": str(e), "timestamp": now_iso()}, code=500)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"visioncore-till-core listening on 0.0.0.0:{PORT}", flush=True)
    server.serve_forever()
